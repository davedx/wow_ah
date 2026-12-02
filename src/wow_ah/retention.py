"""Retention: drop raw Parquet snapshots and aggregate rows older than N days (default 30)."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)


def _file_ts(p: Path) -> int | None:
    try:
        return int(datetime.strptime(p.stem, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


def apply_retention(con, data_dir: Path, days: int, now: int | None = None, vacuum: bool = False) -> dict:
    now = int(now if now is not None else time.time())
    cutoff = now - days * 86400
    out = {"cutoff": cutoff, "days": days}
    deleted_files = 0
    raw = data_dir / "raw"
    if raw.exists():
        for p in raw.rglob("*.parquet"):
            ts = _file_ts(p)
            if ts is not None and ts < cutoff:
                p.unlink()
                deleted_files += 1
        # remove empty dirs left behind
        for d in sorted((x for x in raw.rglob("*") if x.is_dir()), key=lambda x: len(x.parts), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()
    out["parquet_files_deleted"] = deleted_files
    for table, col in (
        ("item_stats", "ts"),
        ("sales", "window_end"),
        ("sales_windows", "window_end"),
        ("snapshots", "ts"),
        ("fetch_log", "attempted_at"),
        ("runs", "started_at"),
    ):
        cur = con.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,))
        out[f"{table}_deleted"] = cur.rowcount
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if vacuum:
        con.execute("VACUUM")
    log.info("retention: %s", out)
    return out
