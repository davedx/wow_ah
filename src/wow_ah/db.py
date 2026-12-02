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

CREATE TABLE IF NOT EXISTS houses (
    ruleset_id   INTEGER NOT NULL,
    house_id     INTEGER NOT NULL,
    name         TEXT,
    faction      TEXT,          -- alliance | horde | neutral
    updated_at   INTEGER,
    PRIMARY KEY (ruleset_id, house_id)
);

CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ruleset_id       INTEGER NOT NULL,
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
CREATE INDEX IF NOT EXISTS snapshots_house_ts ON snapshots (ruleset_id, house_id, kind, ts);
CREATE INDEX IF NOT EXISTS snapshots_ts ON snapshots (ts);

CREATE TABLE IF NOT EXISTS item_stats (
    snapshot_id       INTEGER NOT NULL,
    ruleset_id        INTEGER NOT NULL,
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
CREATE INDEX IF NOT EXISTS item_stats_item ON item_stats (item_id, ruleset_id, house_id, ts);
CREATE INDEX IF NOT EXISTS item_stats_ts ON item_stats (ts);

CREATE TABLE IF NOT EXISTS sales (
    snapshot_id      INTEGER NOT NULL,   -- the later snapshot of the pair
    ruleset_id       INTEGER NOT NULL,
    house_id         INTEGER NOT NULL,
    item_id          INTEGER NOT NULL,
    window_start     INTEGER NOT NULL,
    window_end       INTEGER NOT NULL,
    units_sold       INTEGER NOT NULL,
    gold_copper      INTEGER NOT NULL,
    n_auctions_sold  INTEGER NOT NULL,
    n_ambiguous      INTEGER NOT NULL,
    units_ambiguous  INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS sales_pk ON sales (snapshot_id, item_id);
CREATE INDEX IF NOT EXISTS sales_item ON sales (item_id, ruleset_id, house_id, window_end);
CREATE INDEX IF NOT EXISTS sales_end ON sales (window_end);

-- One row per snapshot pair that was diffed, so hours with zero sales are distinguishable from gaps.
CREATE TABLE IF NOT EXISTS sales_windows (
    snapshot_id    INTEGER PRIMARY KEY,
    ruleset_id     INTEGER NOT NULL,
    house_id       INTEGER NOT NULL,
    window_start   INTEGER NOT NULL,
    window_end     INTEGER NOT NULL,
    n_disappeared  INTEGER,
    n_sold         INTEGER,
    n_ambiguous    INTEGER,
    n_no_buyout    INTEGER,
    n_partial      INTEGER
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
    ruleset_id   INTEGER,
    house_id     INTEGER,
    kind         TEXT,
    attempted_at INTEGER NOT NULL,
    status       TEXT NOT NULL,     -- new | unchanged | not_modified | error
    http_status  INTEGER,
    snapshot_id  INTEGER,
    duration_s   REAL,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS fetch_log_house ON fetch_log (ruleset_id, house_id, kind, attempted_at);
CREATE INDEX IF NOT EXISTS fetch_log_at ON fetch_log (attempted_at);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=60)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=OFF")
    con.executescript(SCHEMA)
    return con
