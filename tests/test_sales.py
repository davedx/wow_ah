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
    assert s == {"n_disappeared": 4, "n_sold": 1, "n_ambiguous": 2, "n_no_buyout": 1, "n_partial": 0, "n_repost_suspect": 0, "n_cancelled": 0}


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


def test_repost_suspects():
    ex = '{"bonus_lists":[1]}'

    def G(aid, qty, buyout, tl, extra=ex):
        d = A(aid, 10, qty, buyout, tl)
        if extra:
            d["item"]["bonus_lists"] = [1]
        return d

    prev = auctions_to_table([G(1, 1, 500, "LONG"), G(2, 1, 500, "LONG"), G(3, 1, 500, "LONG", extra=None)])
    cur = auctions_to_table([
        G(9, 1, 450, "VERY_LONG"),             # same variant, cheaper, new id -> 1 and 2 are suspects
        A(8, 10, 1, 300, "VERY_LONG"),         # cheaper but different variant than 1/2; same variant as 3
    ])
    rows, s = detect_sales(prev, cur, 3600)
    assert rows[0]["units_sold"] == 3
    assert rows[0]["units_repost_suspect"] == 3 and s["n_repost_suspect"] == 3
    # relisted at a higher price is not a suspect (no undercut), nor is a partial buy
    cur2 = auctions_to_table([G(9, 1, 600, "VERY_LONG")])
    rows, s = detect_sales(prev, cur2, 3600)
    assert rows[0]["units_repost_suspect"] == 0
    p2 = auctions_to_table([A(1, 10, 20, 2000, "LONG")])
    c2 = auctions_to_table([A(1, 10, 15, 1500, "LONG"), A(2, 10, 20, 1000, "LONG")])
    rows, s = detect_sales(p2, c2, 3600)
    assert rows[0]["units_sold"] == 5 and rows[0]["units_repost_suspect"] == 0


def test_commodity_cheapest_first_cancel_rule():
    def C(aid, qty, unit, tl="LONG"):
        return {"id": aid, "item": {"id": 7}, "quantity": qty, "unit_price": unit, "time_left": tl}

    prev = auctions_to_table([C(1, 5, 100), C(2, 5, 110), C(3, 5, 120), C(4, 5, 200)])
    # 1 bought entirely, 2 partially bought (cheapest survivor), 3 untouched, 4 vanished above survivors -> cancelled
    cur = auctions_to_table([C(2, 2, 110), C(3, 5, 120)])
    rows, s = detect_sales(prev, cur, 3600, kind="commodities")
    r = rows[0]
    assert r["units_sold"] == 5 + 3 and r["gold_copper"] == 500 + 330
    assert r["units_cancelled"] == 5 and s["n_cancelled"] == 1 and s["n_partial"] == 1
    # the same diff treated as gear has no cancel rule
    rows, s = detect_sales(prev, cur, 3600, kind="auctions")
    assert rows[0]["units_cancelled"] == 0 and rows[0]["units_sold"] == 5 + 3 + 5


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
    # commodity cancellations (3%/h of listings) are mostly caught by the cheapest-first rule;
    # the rest (cancelled at or below the cheapest survivor) are false positives
    assert detected <= 1.1 * true_units
    assert con.execute("SELECT sum(units_cancelled) FROM sales").fetchone()[0] > 0
    # with hourly snapshots, the large majority of real sales should be caught
    assert detected >= 0.6 * true_units


def test_real_snapshot_pair():
    """Two real consecutive hourly snapshots (house 110, filtered to a few items) give the stored sale estimates."""
    import json
    from pathlib import Path

    from wow_ah.parse import extract_auctions

    fx = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "real_pair" / "house110_pair.json").read_text())
    for kind, case in fx.items():
        prev = auctions_to_table(extract_auctions(case["prev"]))
        cur = auctions_to_table(extract_auctions(case["cur"]))
        rows, summ = detect_sales(prev, cur, case["elapsed_seconds"], kind=case["kind"])
        keys = ("units_sold", "units_repost_suspect", "units_cancelled", "n_ambiguous")
        got = {str(r["item_id"]): {k: r[k] for k in keys} for r in rows}
        assert got == case["expected_sales"], kind
        assert summ["n_sold"] > 0
        assert (summ["n_cancelled"] if kind == "commodities" else summ["n_repost_suspect"]) > 0
