"""Item metadata cache from the static namespace."""

from __future__ import annotations

import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

from .api import ApiError, BnetClient

log = logging.getLogger(__name__)

COLUMNS = [
    "item_id", "name", "quality", "class_id", "class_name", "subclass_id", "subclass_name",
    "inventory_type", "item_level", "required_level", "sell_price", "purchase_price",
    "is_stackable", "max_count", "status", "source_ns", "fetched_at",
]


def _loc(v, locale: str):
    """Localised strings come back as a plain string (when ?locale= is given) or a dict of locales."""
    if isinstance(v, dict):
        return v.get(locale) or v.get("en_GB") or v.get("en_US") or next(iter(v.values()), None)
    return v


def parse_item(d: dict, locale: str = "en_GB", source_ns: str | None = None) -> dict:
    q = d.get("quality") or {}
    ic = d.get("item_class") or {}
    isc = d.get("item_subclass") or {}
    inv = d.get("inventory_type") or {}
    stack = d.get("is_stackable")
    return {
        "item_id": int(d["id"]),
        "name": _loc(d.get("name"), locale),
        "quality": (q.get("type") if isinstance(q, dict) else q),
        "class_id": ic.get("id"),
        "class_name": _loc(ic.get("name"), locale),
        "subclass_id": isc.get("id"),
        "subclass_name": _loc(isc.get("name"), locale),
        "inventory_type": inv.get("type") if isinstance(inv, dict) else inv,
        "item_level": d.get("level"),
        "required_level": d.get("required_level"),
        "sell_price": d.get("sell_price"),
        "purchase_price": d.get("purchase_price"),
        "is_stackable": None if stack is None else int(bool(stack)),
        "max_count": d.get("max_count"),
        "status": "ok",
        "source_ns": source_ns,
        "fetched_at": int(time.time()),
    }


def upsert_items(con: sqlite3.Connection, rows: list[dict]) -> None:
    if not rows:
        return
    ph = ",".join("?" * len(COLUMNS))
    con.executemany(
        f"INSERT OR REPLACE INTO items ({','.join(COLUMNS)}) VALUES ({ph})",
        [tuple(r.get(c) for c in COLUMNS) for r in rows],
    )
    con.commit()


def missing_item_ids(con: sqlite3.Connection, retry_missing_after_s: int = 7 * 86400) -> list[int]:
    """Items seen on the AH with no metadata yet (or marked missing long enough ago to retry)."""
    cutoff = int(time.time()) - retry_missing_after_s
    rows = con.execute(
        """
        SELECT DISTINCT s.item_id FROM item_stats s
        LEFT JOIN items i ON i.item_id = s.item_id
        WHERE i.item_id IS NULL OR (i.status = 'missing' AND i.fetched_at < ?)
        """,
        (cutoff,),
    ).fetchall()
    return [r[0] for r in rows]


def fetch_items(client: BnetClient, cfg, item_ids: list[int]) -> list[dict]:
    """Fetch item metadata, trying static-forever-eu first, then the configured fallback namespaces
    (many older items 404 in the Forever namespace but exist in the classic ones)."""
    namespaces = [cfg.api["namespace_static"], *cfg.api.get("namespace_static_fallbacks", [])]
    locale = cfg.api.get("locale", "en_GB")

    def one(iid: int) -> dict | None:
        for ns in namespaces:
            try:
                r = client.get(f"/data/wow/item/{iid}", ns, locale=locale, toggle_slash_on_404=False)
            except ApiError as e:
                log.warning("item %s (%s): %s", iid, ns, e)
                return None
            if r.status == 404:
                continue
            if r.status != 200:
                return None
            try:
                return parse_item(r.json(), locale, ns)
            except Exception as e:  # noqa: BLE001 - keep going on odd items
                log.warning("item %s parse error: %s", iid, e)
                return None
        return {"item_id": iid, "status": "missing", "fetched_at": int(time.time())}

    workers = int(cfg.collector.get("item_fetch_workers", 4))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return [r for r in ex.map(one, item_ids) if r is not None]


def refresh_items(con, client, cfg, limit: int | None = None) -> int:
    ids = missing_item_ids(con)
    if limit:
        ids = ids[:limit]
    if not ids:
        return 0
    log.info("fetching metadata for %d items", len(ids))
    done = 0
    for i in range(0, len(ids), 200):
        rows = fetch_items(client, cfg, ids[i : i + 200])
        upsert_items(con, rows)
        done += len(rows)
    return done
