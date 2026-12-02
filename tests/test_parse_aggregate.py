import json
from pathlib import Path

import pytest

from wow_ah.aggregate import aggregate, weighted_quantile
from wow_ah.parse import auctions_to_table, extract_auctions, normalise_auction

FIX = Path(__file__).resolve().parents[1] / "fixtures"


def test_normalise_classic_shape():
    r = normalise_auction({"id": 5, "item": {"id": 2589, "rand": 0, "seed": 9}, "bid": 80, "buyout": 200,
                           "quantity": 20, "time_left": "LONG"})
    assert r["auction_id"] == 5 and r["item_id"] == 2589 and r["quantity"] == 20
    assert r["buyout"] == 200 and r["unit_price"] == 10.0 and r["item_seed"] == 9
    assert r["item_extra"] is None and r["extra"] is None


def test_normalise_unit_price_shape_and_extras():
    r = normalise_auction({"id": 6, "item": {"id": 7, "modifiers": [{"type": 1}]}, "unit_price": 150,
                           "quantity": 4, "time_left": "SHORT", "something_new": True})
    assert r["unit_price"] == 150.0 and r["buyout"] == 600 and r["bid"] is None
    assert json.loads(r["item_extra"]) == {"modifiers": [{"type": 1}]}
    assert json.loads(r["extra"]) == {"something_new": True}


def test_normalise_bid_only_and_garbage():
    r = normalise_auction({"id": 1, "item": {"id": 2}, "bid": 100, "time_left": "MEDIUM"})
    assert r["buyout"] is None and r["unit_price"] is None and r["quantity"] == 1
    assert normalise_auction({"item": {"id": 2}}) is None
    assert normalise_auction({"id": 3, "item": 44, "buyout": 10})["item_id"] == 44


def test_weighted_quantile():
    assert weighted_quantile([], 0.5) is None
    # 1 unit at 100, 99 units at 10: p10 and median are 10, not influenced by the single pricey unit
    assert weighted_quantile([(100, 1), (10, 99)], 0.1) == 10
    assert weighted_quantile([(100, 1), (10, 99)], 0.5) == 10
    assert weighted_quantile([(1, 1), (2, 1), (3, 1), (4, 1)], 0.5) == 2
    assert weighted_quantile([(5, 3)], 0.1) == 5


def test_aggregate():
    t = auctions_to_table([
        {"id": 1, "item": {"id": 10}, "buyout": 100, "quantity": 10, "time_left": "LONG"},   # 10/unit
        {"id": 2, "item": {"id": 10}, "buyout": 40, "quantity": 2, "time_left": "LONG"},     # 20/unit
        {"id": 3, "item": {"id": 10}, "bid": 5, "quantity": 3, "time_left": "SHORT"},        # bid only
        {"id": 4, "item": {"id": 11}, "buyout": 999, "quantity": 1, "time_left": "SHORT"},
    ])
    a = {r["item_id"]: r for r in aggregate(t)}
    assert a[10]["n_auctions"] == 3 and a[10]["n_buyout_auctions"] == 2
    assert a[10]["total_qty"] == 15 and a[10]["buyout_qty"] == 12
    assert a[10]["min_buyout"] == 10 and a[10]["p10"] == 10 and a[10]["median"] == 10
    assert a[11]["min_buyout"] == 999


def test_real_shapes():
    """Shapes observed by the probe: buyout totals in the auctions feed, unit_price in commodities."""
    a = json.loads((FIX / "probe" / "snapshot_1_110.json").read_text())["auctions"]
    c = json.loads((FIX / "probe" / "commodities_1_110.json").read_text())["auctions"]
    assert all("unit_price" not in x for x in a) and any("buyout" in x for x in a)
    assert all("unit_price" in x and "buyout" not in x and "bid" not in x for x in c)
    t = auctions_to_table(c)
    d = t.to_pydict()
    assert all(b == u * q for b, u, q in zip(d["buyout"], d["unit_price"], d["quantity"]))
    # item modifiers / bonus lists survive in item_extra
    ta = auctions_to_table(a).to_pydict()
    assert any(x and "modifiers" in x for x in ta["item_extra"])


def _fixture_snapshots():
    files = sorted((FIX / "probe").glob("snapshot_*.json")) + sorted((FIX / "probe").glob("commodities_*.json"))
    return files or [FIX / "synthetic" / "snapshot.json"]


@pytest.mark.parametrize("path", _fixture_snapshots(), ids=lambda p: p.name)
def test_parse_fixture_snapshots(path):
    body = json.loads(path.read_text())
    raw = extract_auctions(body)
    t = auctions_to_table(raw)
    assert t.num_rows == len(raw)
    if not raw:  # empty houses (112/115/118); the live API omits the "auctions" key entirely
        return
    d = t.to_pydict()
    assert all(i is not None for i in d["item_id"])
    assert all(q >= 1 for q in d["quantity"])
    for u, b, q in zip(d["unit_price"], d["buyout"], d["quantity"]):
        if b:
            assert u == pytest.approx(b / q, rel=1e-6)
    aggs = aggregate(t)
    assert sum(a["n_auctions"] for a in aggs) == t.num_rows
