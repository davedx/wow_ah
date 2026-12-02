import time

import pyarrow.parquet as pq

from wow_ah import db as dbm
from wow_ah.collect import parquet_relpath, store_snapshot
from wow_ah.parse import auctions_to_table
from wow_ah.retention import apply_retention

DAY = 86400


def _body(n, price):
    return {"auctions": [{"id": i + n * 1000, "item": {"id": 10 + i % 3}, "buyout": price, "quantity": 1,
                          "time_left": "VERY_LONG"} for i in range(5)]}


def test_retention_on_synthetic_old_data(cfg):
    con = dbm.connect(cfg.db_path)
    now = int(time.time())
    ages_days = [45, 31, 29, 5, 0]
    for k, age in enumerate(ages_days):
        ts = now - age * DAY
        status, _ = store_snapshot(con, cfg.data_dir, 1, 2, "auctions", _body(k, 100 + k),
                                   last_modified=None, fetched_at=ts)
        assert status == "new"
        con.execute("INSERT INTO fetch_log (ruleset_id, house_id, kind, attempted_at, status) VALUES (1,2,'auctions',?,'new')", (ts,))
        con.execute("INSERT INTO runs (started_at, status) VALUES (?, 'ok')", (ts,))
    con.commit()
    files_before = sorted(cfg.raw_dir.rglob("*.parquet"))
    assert len(files_before) == 5
    assert con.execute("SELECT count(*) FROM sales_windows").fetchone()[0] == 4

    out = apply_retention(con, cfg.data_dir, days=30, now=now)

    assert out["parquet_files_deleted"] == 2
    assert len(list(cfg.raw_dir.rglob("*.parquet"))) == 3
    assert con.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 3
    assert con.execute("SELECT min(ts) FROM snapshots").fetchone()[0] >= now - 30 * DAY
    assert con.execute("SELECT min(ts) FROM item_stats").fetchone()[0] >= now - 30 * DAY
    assert con.execute("SELECT min(window_end) FROM sales_windows").fetchone()[0] >= now - 30 * DAY
    assert con.execute("SELECT count(*) FROM fetch_log").fetchone()[0] == 3
    assert con.execute("SELECT count(*) FROM runs").fetchone()[0] == 3
    # remaining files are the young ones
    for p in cfg.raw_dir.rglob("*.parquet"):
        ts = int(pq.read_table(p).schema.metadata[b"ts"])
        assert ts >= now - 30 * DAY


def test_retention_window_is_configurable(cfg):
    con = dbm.connect(cfg.db_path)
    now = int(time.time())
    for k, age in enumerate([10, 3]):
        store_snapshot(con, cfg.data_dir, 1, 2, "auctions", _body(k, 50), last_modified=None, fetched_at=now - age * DAY)
    apply_retention(con, cfg.data_dir, days=7, now=now)
    assert con.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 1
    assert len(list(cfg.raw_dir.rglob("*.parquet"))) == 1


def test_parquet_layout(cfg):
    assert parquet_relpath(1, 2, "auctions", 0) == "raw/1/2/19700101T000000Z.parquet"
    assert parquet_relpath(1, 2, "commodities", 0) == "raw/1/2/commodities/19700101T000000Z.parquet"
    t = auctions_to_table(_body(0, 1)["auctions"])
    assert t.num_rows == 5
