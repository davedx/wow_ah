"""Hourly collector: fetch every ruleset/house snapshot, store raw Parquet + SQLite aggregates + sales."""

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


def parquet_relpath(ruleset_id: int, house_id: int, kind: str, ts: int) -> str:
    sub = f"{ruleset_id}/{house_id}" if kind == "auctions" else f"{ruleset_id}/{house_id}/{kind}"
    return f"raw/{sub}/{ts_label(ts)}.parquet"


def content_hash(auctions: list) -> str:
    """Hash of the auction list only, so volatile envelope fields don't defeat dedup."""
    h = hashlib.sha256()
    for a in sorted(auctions, key=lambda a: a.get("id", 0) if isinstance(a, dict) else 0):
        h.update(json.dumps(a, sort_keys=True, separators=(",", ":")).encode())
    return h.hexdigest()


def last_snapshot(con, ruleset_id, house_id, kind):
    return con.execute(
        "SELECT * FROM snapshots WHERE ruleset_id=? AND house_id=? AND kind=? ORDER BY ts DESC, snapshot_id DESC LIMIT 1",
        (ruleset_id, house_id, kind),
    ).fetchone()


def store_snapshot(
    con,
    data_dir: Path,
    ruleset_id: int,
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
    prev = last_snapshot(con, ruleset_id, house_id, kind)
    if prev is not None and prev["content_hash"] == chash:
        return "unchanged", prev["snapshot_id"]

    ts = ts_from_last_modified(last_modified, fetched_at)
    if prev is not None and ts <= prev["ts"]:
        # Changed content but no newer Last-Modified: fall back to fetch time so ordering holds.
        ts = max(fetched_at, prev["ts"] + 1)
    table = auctions_to_table(auctions)
    rel = parquet_relpath(ruleset_id, house_id, kind, ts)
    path = data_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        b"ruleset_id": str(ruleset_id).encode(),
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
        """INSERT INTO snapshots (ruleset_id, house_id, kind, ts, fetched_at, last_modified, content_hash,
                                  n_auctions, n_items, bytes, parquet_path, prev_snapshot_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ruleset_id, house_id, kind, ts, fetched_at, last_modified, chash, table.num_rows, len(aggs),
         n_bytes, rel, prev["snapshot_id"] if prev is not None else None),
    )
    sid = cur.lastrowid
    con.executemany(
        """INSERT INTO item_stats (snapshot_id, ruleset_id, house_id, ts, item_id, n_auctions, n_buyout_auctions,
                                   total_qty, buyout_qty, min_buyout, p10, median)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(sid, ruleset_id, house_id, ts, a["item_id"], a["n_auctions"], a["n_buyout_auctions"], a["total_qty"],
          a["buyout_qty"], a["min_buyout"], a["p10"], a["median"]) for a in aggs],
    )

    if prev is not None and prev["parquet_path"] and (data_dir / prev["parquet_path"]).exists():
        prev_table = pq.read_table(data_dir / prev["parquet_path"])
        rows, summ = detect_sales(prev_table, table, ts - prev["ts"], bucket_min_minutes)
        con.executemany(
            """INSERT INTO sales (snapshot_id, ruleset_id, house_id, item_id, window_start, window_end, units_sold,
                                  gold_copper, n_auctions_sold, n_ambiguous, units_ambiguous)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            [(sid, ruleset_id, house_id, r["item_id"], prev["ts"], ts, r["units_sold"], r["gold_copper"],
              r["n_auctions_sold"], r["n_ambiguous"], r["units_ambiguous"]) for r in rows],
        )
        con.execute(
            """INSERT INTO sales_windows (snapshot_id, ruleset_id, house_id, window_start, window_end, n_disappeared,
                                          n_sold, n_ambiguous, n_no_buyout, n_partial) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (sid, ruleset_id, house_id, prev["ts"], ts, summ["n_disappeared"], summ["n_sold"], summ["n_ambiguous"],
             summ["n_no_buyout"], summ["n_partial"]),
        )
    con.commit()
    return "new", sid


class Collector:
    def __init__(self, cfg, client: BnetClient | None = None):
        self.cfg = cfg
        self.client = client or make_client(cfg)
        self.con = dbm.connect(cfg.db_path)
        self.dyn = cfg.api["namespace_dynamic"]
        self.buckets = {**DEFAULT_BUCKET_MIN_MINUTES, **cfg.raw.get("sales", {}).get("bucket_min_minutes", {})}
        self.kinds = cfg.collector.get("kinds", ["auctions"])

    def discover(self) -> list[tuple[int, int, str]]:
        """Returns [(ruleset_id, house_id, house_name)] and refreshes the rulesets/houses tables."""
        now = int(time.time())
        r = self.client.get("/data/wow/ruleset/index", self.dyn, locale=self.cfg.api.get("locale"))
        if r.status != 200:
            raise ApiError(f"ruleset index: HTTP {r.status}", r.status)
        body = r.json()
        rulesets = body.get("rulesets") or body.get("results") or []
        wanted = set(self.cfg.collector.get("rulesets") or [])
        out = []
        for rs in rulesets:
            rid = rs.get("id")
            if rid is None or (wanted and rid not in wanted):
                continue
            name = rs.get("name")
            if isinstance(name, dict):
                name = name.get("en_GB") or next(iter(name.values()), None)
            self.con.execute("INSERT OR REPLACE INTO rulesets VALUES (?,?,?)", (rid, name, now))
            ar = self.client.get(f"/data/wow/ruleset/{rid}/auctions/", self.dyn, locale=self.cfg.api.get("locale"))
            if ar.status != 200:
                log.error("auction index for ruleset %s: HTTP %s", rid, ar.status)
                continue
            ab = ar.json()
            houses = ab.get("auctions") or ab.get("auction_houses") or ab.get("houses") or []
            for h in houses:
                hid = h.get("id")
                hname = h.get("name")
                if isinstance(hname, dict):
                    hname = hname.get("en_GB") or next(iter(hname.values()), None)
                self.con.execute(
                    "INSERT OR REPLACE INTO houses VALUES (?,?,?,?,?)", (rid, hid, hname, faction_of(hname), now)
                )
                out.append((rid, hid, hname))
        self.con.commit()
        return out

    def fetch_house(self, run_id: int, rid: int, hid: int, kind: str) -> str:
        t0 = time.time()
        path = f"/data/wow/ruleset/{rid}/auctions/{hid}" + ("" if kind == "auctions" else f"/{kind}")
        prev = last_snapshot(self.con, rid, hid, kind)
        ims = prev["last_modified"] if prev is not None else None
        status, http_status, sid, err = "error", None, None, None
        try:
            r = self.client.get(path, self.dyn, if_modified_since=ims, locale=self.cfg.api.get("locale"))
            http_status = r.status
            if r.status == 304:
                status, sid = "not_modified", prev["snapshot_id"]
            elif r.status == 200:
                status, sid = store_snapshot(
                    self.con, self.cfg.data_dir, rid, hid, kind, r.json(),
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
            """INSERT INTO fetch_log (run_id, ruleset_id, house_id, kind, attempted_at, status, http_status,
                                      snapshot_id, duration_s, error) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (run_id, rid, hid, kind, int(t0), status, http_status, sid, round(time.time() - t0, 2), err),
        )
        self.con.commit()
        log.info("ruleset %s house %s %s: %s (%.1fs)%s", rid, hid, kind, status, time.time() - t0,
                 f" {err}" if err else "")
        return status

    def run(self) -> dict:
        started = int(time.time())
        run_id = self.con.execute("INSERT INTO runs (started_at, status) VALUES (?, 'running')", (started,)).lastrowid
        self.con.commit()
        counts = {"new": 0, "unchanged": 0, "not_modified": 0, "error": 0}
        note = None
        try:
            houses = self.discover()
            for rid, hid, _ in houses:
                for kind in self.kinds:
                    counts[self.fetch_house(run_id, rid, hid, kind)] += 1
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
        log.info("run %s %s: %s", run_id, status, counts)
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
