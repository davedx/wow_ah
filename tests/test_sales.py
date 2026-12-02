from wow_ah.parse import auctions_to_table
from wow_ah.sales import detect_sales


def A(aid, item, qty, buyout, tl, bid=None):
    d = {"id": aid, "item": {"id": item}, "quantity": qty, "time_left": tl}
    if buyout:
        d["buyout"] = buyout
    if bid:
        d["bid"] = bid
    return d


def test_sale_vs_expiry_vs_bid_only():
    prev = auctions_to_table([
        A(1, 10, 5, 500, "VERY_LONG"),   # disappears: cannot have expired -> sale
        A(2, 10, 1, 120, "SHORT"),       # disappears: may have expired -> ambiguous
        A(3, 11, 1, 0, "LONG", bid=50),  # bid-only: ignored
        A(4, 11, 2, 300, "LONG"),        # still there
        A(5, 12, 1, 70, "MEDIUM"),       # disappears after 1h: MEDIUM guarantees only 30m -> ambiguous
    ])
    cur = auctions_to_table([A(4, 11, 2, 300, "LONG"), A(6, 12, 1, 80, "VERY_LONG")])
    rows, s = detect_sales(prev, cur, elapsed_seconds=3600)
    r = {x["item_id"]: x for x in rows}
    assert r[10]["units_sold"] == 5 and r[10]["gold_copper"] == 500 and r[10]["n_auctions_sold"] == 1
    assert r[10]["n_ambiguous"] == 1 and r[10]["units_ambiguous"] == 1
    assert 11 not in r
    assert r[12]["units_sold"] == 0 and r[12]["n_ambiguous"] == 1
    assert s == {"n_disappeared": 4, "n_sold": 1, "n_ambiguous": 2, "n_no_buyout": 1, "n_partial": 0}


def test_medium_counts_as_sale_on_short_gap():
    prev = auctions_to_table([A(5, 12, 1, 70, "MEDIUM")])
    cur = auctions_to_table([])
    rows, _ = detect_sales(prev, cur, elapsed_seconds=20 * 60)
    assert rows[0]["units_sold"] == 1


def test_long_gap_makes_everything_ambiguous():
    prev = auctions_to_table([A(1, 10, 1, 100, "LONG"), A(2, 10, 1, 100, "VERY_LONG")])
    rows, s = detect_sales(prev, auctions_to_table([]), elapsed_seconds=5 * 3600)
    assert rows[0]["units_sold"] == 1 and s["n_ambiguous"] == 1  # LONG (>=2h) ambiguous, VERY_LONG (>=8h) still a sale
    rows, s = detect_sales(prev, auctions_to_table([]), elapsed_seconds=9 * 3600)
    assert s["n_sold"] == 0 and s["n_ambiguous"] == 2


def test_partial_quantity_drop():
    prev = auctions_to_table([A(1, 10, 20, 2000, "LONG")])
    cur = auctions_to_table([A(1, 10, 15, 1500, "LONG")])
    rows, s = detect_sales(prev, cur, 3600)
    assert rows[0]["units_sold"] == 5 and rows[0]["gold_copper"] == 500 and s["n_partial"] == 1


def test_custom_buckets():
    prev = auctions_to_table([A(1, 10, 1, 100, "LONG")])
    _, s = detect_sales(prev, auctions_to_table([]), 3 * 3600, {"LONG": 8 * 60})
    assert s["n_sold"] == 1


def test_against_simulated_ground_truth(simulated):
    """Every detected sale must be a real sale in the simulator (no false positives without cancellations)."""
    import sqlite3

    cfg, market = simulated["cfg"], simulated["market"]
    con = sqlite3.connect(cfg.db_path)
    detected = con.execute("SELECT sum(units_sold) FROM sales").fetchone()[0]
    true_units = sum(q for h in market.truth_sold.values() for (_, _, q, _) in h)
    assert detected > 0
    assert detected <= true_units
    # with hourly snapshots, the large majority of real sales should be caught
    assert detected >= 0.6 * true_units
