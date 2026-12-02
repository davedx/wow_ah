"""SQLite (WAL) store for snapshot metadata, per-item aggregates, sales estimates and item metadata.

All timestamps are INTEGER unix seconds, UTC. Prices are copper (1g = 10000c).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS rulesets (
    ruleset_id   INTEGER PRIMARY KEY,
    name         TEXT,
    updated_at   INTEGER
);

-- House ids are global (the API ignores the ruleset in the URL). group_id / group_label come from
-- config.toml [houses] and are rewritten on every collector run and every analysis connect.
CREATE TABLE IF NOT EXISTS houses (
    house_id     INTEGER PRIMARY KEY,
    name         TEXT,
    faction      TEXT,          -- alliance | horde | neutral
    group_id     INTEGER,       -- connected market (A + H + Blackwater), from config
    group_label  TEXT,
    updated_at   INTEGER
);

CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    house_id         INTEGER NOT NULL,
    kind             TEXT NOT NULL DEFAULT 'auctions',
    ts               INTEGER NOT NULL,   -- data time: Last-Modified if given, else fetched_at
    fetched_at       INTEGER NOT NULL,
    last_modified    TEXT,
    content_hash     TEXT NOT NULL,
    n_auctions       INTEGER,
    n_items          INTEGER,
    bytes            INTEGER,
    parquet_path     TEXT,               -- relative to data/
    prev_snapshot_id INTEGER
);
CREATE INDEX IF NOT EXISTS snapshots_house_ts ON snapshots (house_id, kind, ts);
CREATE INDEX IF NOT EXISTS snapshots_ts ON snapshots (ts);

CREATE TABLE IF NOT EXISTS item_stats (
    snapshot_id       INTEGER NOT NULL,
    house_id          INTEGER NOT NULL,
    ts                INTEGER NOT NULL,
    item_id           INTEGER NOT NULL,
    n_auctions        INTEGER NOT NULL,
    n_buyout_auctions INTEGER NOT NULL,
    total_qty         INTEGER NOT NULL,
    buyout_qty        INTEGER NOT NULL,
    min_buyout        REAL,              -- per unit
    p10               REAL,              -- per unit, quantity-weighted
    median            REAL               -- per unit, quantity-weighted
);
-- Plain rowid tables (not WITHOUT ROWID): DuckDB's sqlite scanner can only parallelise rowid tables (~5x faster).
CREATE UNIQUE INDEX IF NOT EXISTS item_stats_pk ON item_stats (snapshot_id, item_id);
CREATE INDEX IF NOT EXISTS item_stats_item ON item_stats (item_id, house_id, ts);
CREATE INDEX IF NOT EXISTS item_stats_ts ON item_stats (ts);

CREATE TABLE IF NOT EXISTS sales (
    snapshot_id      INTEGER NOT NULL,   -- the later snapshot of the pair
    house_id         INTEGER NOT NULL,
    kind             TEXT NOT NULL,      -- auctions | commodities (an item only ever appears in one)
    item_id          INTEGER NOT NULL,
    window_start     INTEGER NOT NULL,
    window_end       INTEGER NOT NULL,
    units_sold       INTEGER NOT NULL,
    gold_copper      INTEGER NOT NULL,
    n_auctions_sold  INTEGER NOT NULL,
    n_ambiguous      INTEGER NOT NULL,
    units_ambiguous  INTEGER NOT NULL,
    units_repost_suspect INTEGER NOT NULL DEFAULT 0, -- gear: of units_sold, relisted cheaper (likely cancel+undercut)
    units_cancelled  INTEGER NOT NULL DEFAULT 0      -- commodities: vanished above a surviving cheaper listing
);
CREATE UNIQUE INDEX IF NOT EXISTS sales_pk ON sales (snapshot_id, item_id);
CREATE INDEX IF NOT EXISTS sales_item ON sales (item_id, house_id, window_end);
CREATE INDEX IF NOT EXISTS sales_end ON sales (window_end);

-- One row per snapshot pair that was diffed, so hours with zero sales are distinguishable from gaps.
CREATE TABLE IF NOT EXISTS sales_windows (
    snapshot_id    INTEGER PRIMARY KEY,
    house_id       INTEGER NOT NULL,
    kind           TEXT NOT NULL,
    window_start   INTEGER NOT NULL,
    window_end     INTEGER NOT NULL,
    n_disappeared  INTEGER,
    n_sold         INTEGER,
    n_ambiguous    INTEGER,
    n_no_buyout    INTEGER,
    n_partial      INTEGER,
    n_repost_suspect INTEGER DEFAULT 0,
    n_cancelled    INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS sales_windows_end ON sales_windows (window_end);

CREATE TABLE IF NOT EXISTS items (
    item_id          INTEGER PRIMARY KEY,
    name             TEXT,
    quality          TEXT,
    class_id         INTEGER,
    class_name       TEXT,
    subclass_id      INTEGER,
    subclass_name    TEXT,
    inventory_type   TEXT,
    item_level       INTEGER,
    required_level   INTEGER,
    sell_price       INTEGER,   -- vendor sell price per unit, copper
    purchase_price   INTEGER,
    is_stackable     INTEGER,
    max_count        INTEGER,
    status           TEXT,      -- ok | missing
    source_ns        TEXT,      -- static namespace the metadata came from
    fetched_at       INTEGER
);
CREATE INDEX IF NOT EXISTS items_name ON items (name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS runs (
    run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   INTEGER NOT NULL,
    finished_at  INTEGER,
    status       TEXT,
    n_new        INTEGER,
    n_unchanged  INTEGER,
    n_errors     INTEGER,
    note         TEXT
);

CREATE TABLE IF NOT EXISTS fetch_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       INTEGER,
    house_id     INTEGER,
    kind         TEXT,
    attempted_at INTEGER NOT NULL,
    status       TEXT NOT NULL,     -- new | unchanged | not_modified | error
    http_status  INTEGER,
    last_modified TEXT,             -- Last-Modified seen on this fetch (used for If-Modified-Since)
    snapshot_id  INTEGER,
    duration_s   REAL,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS fetch_log_house ON fetch_log (house_id, kind, attempted_at);
CREATE INDEX IF NOT EXISTS fetch_log_at ON fetch_log (attempted_at);
"""


def sync_groups(con: sqlite3.Connection, cfg) -> None:
    """Write config.toml [houses] groups onto the houses table."""
    groups = cfg.raw.get("houses", {}).get("groups", [])
    con.execute("UPDATE houses SET group_id = NULL, group_label = NULL")
    for g in groups:
        for hid in g.get("houses", []):
            con.execute("UPDATE houses SET group_id = ?, group_label = ? WHERE house_id = ?",
                        (int(g["id"]), str(g.get("ruleset", f"group {g['id']}")), int(hid)))
    con.commit()


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=60)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=OFF")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


MIGRATIONS = [  # (table, column, DDL) added after the first real data was collected
    ("sales", "units_repost_suspect", "INTEGER NOT NULL DEFAULT 0"),
    ("sales_windows", "n_repost_suspect", "INTEGER DEFAULT 0"),
    ("sales", "units_cancelled", "INTEGER NOT NULL DEFAULT 0"),
    ("sales_windows", "n_cancelled", "INTEGER DEFAULT 0"),
]


def _migrate(con: sqlite3.Connection) -> None:
    for table, col, ddl in MIGRATIONS:
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    con.commit()
