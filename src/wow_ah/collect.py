"""Collector: fetch every house's auctions + commodities feed, store raw Parquet + SQLite aggregates + sales.

House ids are global: /data/wow/ruleset/{id}/auctions/{house} returns the same data for every ruleset id
(verified by the probe, see docs/API_NOTES.md), so each house is fetched once per run.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import pyarrow.parquet as pq

from . import db as dbm
from .aggregate import aggregate
from .api import ApiError, BnetClient, make_client
from .items import refresh_items
from .parse import auctions_to_table, extract_auctions
from .sales import DEFAULT_BUCKET_MIN_MINUTES, detect_sales

log = logging.getLogger(__name__)


def faction_of(name: str | None) -> str:
    n = (name or "").lower()
    if "alliance" in n:
        return "alliance"
    if "horde" in n:
        return "horde"
    return "neutral"


def ts_from_last_modified(lm: str | None, fallback: int) -> int:
    if not lm:
        return fallback
    try:
        return int(parsedate_to_datetime(lm).timestamp())
    except (TypeError, ValueError):
        return fallback


def ts_label(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def parquet_relpath(house_id: int, kind: str, ts: int) -> str:
    sub = f"{house_id}" if kind == "auctions" else f"{house_id}/{kind}"
    return f"raw/{sub}/{ts_label(ts)}.parquet"


def content_hash(auctions: list) -> str:
    """Hash of the auction list only, so volatile envelope fields don't defeat dedup."""
    h = hashlib.sha256()
    for a in sorted(auctions, key=lambda a: a.get("id", 0) if isinstance(a, dict) else 0):
        h.update(json.dumps(a, sort_keys=True, separators=(",", ":")).encode())
    return h.hexdigest()


def last_snapshot(con, house_id, kind):
    return con.execute(
        "SELECT * FROM snapshots WHERE house_id=? AND kind=? ORDER BY ts DESC, snapshot_id DESC LIMIT 1",
        (house_id, kind),
    ).fetchone()


def store_snapshot(
    con,
    data_dir: Path,
    house_id: int,
    kind: str,
    body,
    *,
    last_modified: str | None,
    fetched_at: int,
    n_bytes: int = 0,
    bucket_min_minutes: dict | None = None,
) -> tuple[str, int | None]:
    """Process one fetched snapshot body. Returns ('new'|'unchanged', snapshot_id)."""
    auctions = extract_auctions(body)
    chash = content_hash(auctions)
    prev = last_snapshot(con, house_id, kind)
    if prev is not None and prev["content_hash"] == chash:
        return "unchanged", prev["snapshot_id"]

    ts = ts_from_last_modified(last_modified, fetched_at)
    if prev is not None and ts <= prev["ts"]:
        # Changed content but no newer Last-Modified: fall back to fetch time so ordering holds.
        ts = max(fetched_at, prev["ts"] + 1)
    # Sorted by item then price: ~19% smaller zstd files, and cheapest-first reads per item.
    table = auctions_to_table(auctions).sort_by([("item_id", "ascending"), ("unit_price", "ascending")])
    rel = parquet_relpath(house_id, kind, ts)
    path = data_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        b"house_id": str(house_id).encode(),
        b"kind": kind.encode(),
        b"ts": str(ts).encode(),
        b"last_modified": (last_modified or "").encode(),
    }
    table = table.replace_schema_metadata(meta)
    tmp = path.with_suffix(".parquet.tmp")
    pq.write_table(table, tmp, compression="zstd", compression_level=6)
    tmp.replace(path)

    aggs = aggregate(table)
    cur = con.execute(
        """INSERT INTO snapshots (house_id, kind, ts, fetched_at, last_modified, content_hash,
                                  n_auctions, n_items, bytes, parquet_path, prev_snapshot_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (house_id, kind, ts, fetched_at, last_modified, chash, table.num_rows, len(aggs),
         n_bytes, rel, prev["snapshot_id"] if prev is not None else None),
    )
    sid = cur.lastrowid
    con.executemany(
        """INSERT INTO item_stats (snapshot_id, house_id, ts, item_id, n_auctions, n_buyout_auctions,
                                   total_qty, buyout_qty, min_buyout, p10, median)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        [(sid, house_id, ts, a["item_id"], a["n_auctions"], a["n_buyout_auctions"], a["total_qty"],
          a["buyout_qty"], a["min_buyout"], a["p10"], a["median"]) for a in aggs],
    )

    if prev is not None and prev["parquet_path"] and (data_dir / prev["parquet_path"]).exists():
        prev_table = pq.read_table(data_dir / prev["parquet_path"])
        rows, summ = detect_sales(prev_table, table, ts - prev["ts"], bucket_min_minutes, kind)
        con.executemany(
            """INSERT INTO sales (snapshot_id, house_id, kind, item_id, window_start, window_end, units_sold,
                                  gold_copper, n_auctions_sold, n_ambiguous, units_ambiguous, units_repost_suspect,
                                  units_cancelled)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(sid, house_id, kind, r["item_id"], prev["ts"], ts, r["units_sold"], r["gold_copper"],
              r["n_auctions_sold"], r["n_ambiguous"], r["units_ambiguous"], r["units_repost_suspect"],
              r["units_cancelled"]) for r in rows],
        )
        con.execute(
            """INSERT INTO sales_windows (snapshot_id, house_id, kind, window_start, window_end, n_disappeared,
                                          n_sold, n_ambiguous, n_no_buyout, n_partial, n_repost_suspect, n_cancelled)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, house_id, kind, prev["ts"], ts, summ["n_disappeared"], summ["n_sold"], summ["n_ambiguous"],
             summ["n_no_buyout"], summ["n_partial"], summ["n_repost_suspect"], summ["n_cancelled"]),
        )
    con.commit()
    return "new", sid


def rebuild_sales(con, data_dir: Path, bucket_min_minutes: dict | None = None) -> int:
    """Recompute sales / sales_windows from the retained raw Parquet (e.g. after changing the method)."""
    con.execute("DELETE FROM sales")
    con.execute("DELETE FROM sales_windows")
    snaps = con.execute(
        "SELECT snapshot_id, house_id, kind, ts, parquet_path FROM snapshots ORDER BY house_id, kind, ts").fetchall()
    n = 0
    prev, prev_table = None, None
    for sn in snaps:
        path = data_dir / sn["parquet_path"] if sn["parquet_path"] else None
        table = pq.read_table(path) if path is not None and path.exists() else None
        if prev is not None and (prev["house_id"], prev["kind"]) == (sn["house_id"], sn["kind"]) \
                and prev_table is not None and table is not None:
            rows, summ = detect_sales(prev_table, table, sn["ts"] - prev["ts"], bucket_min_minutes, sn["kind"])
            con.executemany(
                """INSERT INTO sales (snapshot_id, house_id, kind, item_id, window_start, window_end, units_sold,
                                      gold_copper, n_auctions_sold, n_ambiguous, units_ambiguous, units_repost_suspect,
                                      units_cancelled)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [(sn["snapshot_id"], sn["house_id"], sn["kind"], r["item_id"], prev["ts"], sn["ts"], r["units_sold"],
                  r["gold_copper"], r["n_auctions_sold"], r["n_ambiguous"], r["units_ambiguous"],
                  r["units_repost_suspect"], r["units_cancelled"]) for r in rows])
            con.execute(
                """INSERT INTO sales_windows (snapshot_id, house_id, kind, window_start, window_end, n_disappeared,
                                              n_sold, n_ambiguous, n_no_buyout, n_partial, n_repost_suspect, n_cancelled)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sn["snapshot_id"], sn["house_id"], sn["kind"], prev["ts"], sn["ts"], summ["n_disappeared"],
                 summ["n_sold"], summ["n_ambiguous"], summ["n_no_buyout"], summ["n_partial"], summ["n_repost_suspect"],
                 summ["n_cancelled"]))
            n += 1
        prev, prev_table = sn, table
    con.commit()
    return n


class Collector:
    def __init__(self, cfg, client: BnetClient | None = None):
        self.cfg = cfg
        self.client = client or make_client(cfg)
        self.con = dbm.connect(cfg.db_path)
        self.dyn = cfg.api["namespace_dynamic"]
        self.locale = cfg.api.get("locale")
        self.buckets = {**DEFAULT_BUCKET_MIN_MINUTES, **cfg.raw.get("sales", {}).get("bucket_min_minutes", {})}
        self.kinds = cfg.collector.get("kinds", ["auctions", "commodities"])
        self.via = int(cfg.collector.get("fetch_via_ruleset", 1))

    def discover(self) -> list[tuple[int, str]]:
        """Refresh rulesets/houses tables. Returns [(house_id, name)], the union over all rulesets' indexes."""
        now = int(time.time())
        r = self.client.get("/data/wow/ruleset/index", self.dyn, locale=self.locale)
        if r.status != 200:
            raise ApiError(f"ruleset index: HTTP {r.status}", r.status)
        rulesets = r.json().get("rulesets") or []
        houses: dict[int, str] = {}
        for rs in rulesets:
            rid = rs.get("id")
            if rid is None:
                continue
            name = rs.get("name")
            if name is None:  # the index only has ids; names come from /data/wow/ruleset/{id}
                d = self.client.get(f"/data/wow/ruleset/{rid}", self.dyn, locale=self.locale)
                name = d.json().get("name") if d.status == 200 else None
            self.con.execute("INSERT OR REPLACE INTO rulesets VALUES (?,?,?)", (rid, name, now))
            ar = self.client.get(f"/data/wow/ruleset/{rid}/auctions/", self.dyn, locale=self.locale)
            if ar.status != 200:
                log.error("auction index for ruleset %s: HTTP %s", rid, ar.status)
                continue
            for h in ar.json().get("auctions") or []:
                if h.get("id") is not None:
                    houses[int(h["id"])] = h.get("name")
        for hid, hname in houses.items():
            self.con.execute(
                """INSERT INTO houses (house_id, name, faction, updated_at) VALUES (?,?,?,?)
                   ON CONFLICT(house_id) DO UPDATE SET name=excluded.name, faction=excluded.faction,
                   updated_at=excluded.updated_at""",
                (hid, hname, faction_of(hname), now))
        self.con.commit()
        dbm.sync_groups(self.con, self.cfg)
        ungrouped = [h for (h,) in self.con.execute("SELECT house_id FROM houses WHERE group_id IS NULL")]
        if ungrouped:
            log.warning("houses not in any config.toml [houses] group: %s", ungrouped)
        return sorted(houses.items())

    def fetch_house(self, run_id: int, hid: int, kind: str) -> str:
        t0 = time.time()
        path = f"/data/wow/ruleset/{self.via}/auctions/{hid}" + ("" if kind == "auctions" else f"/{kind}")
        prev = last_snapshot(self.con, hid, kind)
        # Last-Modified of the latest successful fetch, not of the latest stored snapshot: an unchanged
        # (deduplicated) feed would otherwise never get a cheap 304.
        seen = self.con.execute(
            "SELECT last_modified FROM fetch_log WHERE house_id=? AND kind=? AND status IN ('new','unchanged') "
            "AND last_modified IS NOT NULL ORDER BY id DESC LIMIT 1", (hid, kind)).fetchone()
        ims = seen[0] if seen is not None else (prev["last_modified"] if prev is not None else None)
        status, http_status, sid, err, lm = "error", None, None, None, None
        try:
            r = self.client.get(path, self.dyn, if_modified_since=ims, locale=self.locale)
            http_status = r.status
            lm = r.last_modified
            if r.status == 304:
                status, sid = "not_modified", prev["snapshot_id"]
            elif r.status == 200:
                status, sid = store_snapshot(
                    self.con, self.cfg.data_dir, hid, kind, r.json(),
                    last_modified=r.last_modified, fetched_at=int(time.time()), n_bytes=len(r.content),
                    bucket_min_minutes=self.buckets,
                )
            else:
                err = f"HTTP {r.status}"
        except Exception as e:  # noqa: BLE001 - one bad house must not stop the run
            self.con.rollback()
            err = f"{type(e).__name__}: {e}"
            log.exception("fetch %s failed", path)
        self.con.execute(
            """INSERT INTO fetch_log (run_id, house_id, kind, attempted_at, status, http_status, last_modified,
                                      snapshot_id, duration_s, error) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (run_id, hid, kind, int(t0), status, http_status, lm, sid, round(time.time() - t0, 2), err),
        )
        self.con.commit()
        log.info("house %s %s: %s (%.1fs)%s", hid, kind, status, time.time() - t0, f" {err}" if err else "")
        return status

    def run(self, fetch_items: bool = True) -> dict:
        started = int(time.time())
        run_id = self.con.execute("INSERT INTO runs (started_at, status) VALUES (?, 'running')", (started,)).lastrowid
        self.con.commit()
        counts = {"new": 0, "unchanged": 0, "not_modified": 0, "error": 0}
        note = None
        try:
            for hid, _ in self.discover():
                for kind in self.kinds:
                    counts[self.fetch_house(run_id, hid, kind)] += 1
            if fetch_items:
                try:
                    n = refresh_items(self.con, self.client, self.cfg)
                    if n:
                        log.info("item metadata: %d items fetched", n)
                except Exception as e:  # noqa: BLE001
                    log.exception("item metadata refresh failed")
                    note = f"items: {e}"
            status = "ok" if counts["error"] == 0 else "partial"
        except Exception as e:  # noqa: BLE001
            log.exception("collector run failed")
            status, note = "failed", f"{type(e).__name__}: {e}"
        self.con.execute(
            "UPDATE runs SET finished_at=?, status=?, n_new=?, n_unchanged=?, n_errors=?, note=? WHERE run_id=?",
            (int(time.time()), status, counts["new"], counts["unchanged"] + counts["not_modified"], counts["error"],
             note, run_id),
        )
        self.con.commit()
        log.info("run %s %s in %.0fs: %s", run_id, status, time.time() - started, counts)
        return {"run_id": run_id, "status": status, **counts, "note": note}


@contextlib.contextmanager
def run_lock(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    f = open(data_dir / "collect.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise SystemExit("another collector run is in progress")
    try:
        yield
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()
