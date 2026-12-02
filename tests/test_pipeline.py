"""End-to-end: collector over a simulated market, then every analysis command."""

import sqlite3

from wow_ah import analysis as an
from wow_ah.collect import store_snapshot
from wow_ah import db as dbm
from wow_ah.health import health


def test_collector_runs(simulated):
    res = simulated["results"]
    assert all(r["status"] == "ok" for r in res)
    assert res[0]["new"] == 3
    con = sqlite3.connect(simulated["cfg"].db_path)
    assert con.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 3 * len(res)
    assert con.execute("SELECT count(*) FROM items WHERE status='ok'").fetchone()[0] >= 6
    assert con.execute("SELECT count(DISTINCT faction) FROM houses").fetchone()[0] == 3


def test_dedup_not_modified_and_hash(simulated):
    col = simulated["collector"]
    col.run()  # picks up the market's last step
    r = col.run()  # nothing changed since -> 304 for every house
    assert r["not_modified"] == 3 and r["new"] == 0
    # same content with a different Last-Modified is still deduplicated by content hash
    m = simulated["market"]
    body = m.body(2)
    status, _ = store_snapshot(col.con, simulated["cfg"].data_dir, 1, 2, "auctions", body,
                               last_modified="Wed, 01 Jan 2031 00:00:00 GMT", fetched_at=0)
    assert status == "unchanged"


def test_health(simulated):
    h = health(dbm.connect(simulated["cfg"].db_path))
    assert len(h["houses"]) == 3
    for x in h["houses"]:
        assert x["snapshots_total"] > 100


def test_analysis_commands(simulated):
    cfg = simulated["cfg"]
    con = an.connect(cfg)
    fr = an.freshness(con)
    assert fr["history_days"] > 8

    found = an.resolve_items(con, "black lotus")
    assert found[0][0] == 13468
    assert an.resolve_items(con, "lotus")[0][0] == 13468
    rows = an.price(con, [13468])
    assert len(rows) == 3 and all(r["med7_g"] for r in rows)
    horde = next(r for r in rows if r["faction"] == "horde")
    alliance = next(r for r in rows if r["faction"] == "alliance")
    assert horde["med7_g"] > alliance["med7_g"]  # simulator prices Horde 30% higher

    s = an.seasonality(con, 13468)
    assert len(s["by_hour"]) == 24 and len(s["by_weekday"]) == 7
    by_h = {r["hour_local"]: r for r in s["by_hour"]}
    # simulator: expensive 18-22 UTC (19-23 Amsterdam in winter), cheap 03-07 UTC
    assert by_h[20]["price_index"] > by_h[5]["price_index"]

    vf = an.vendor_flips(con, cfg)
    assert any(r["item"] == "Mageweave Cloth" for r in vf)
    assert all(r["profit_g"] > 0 for r in vf)

    arb = an.arbitrage(con, cfg, include_thin=True)
    assert arb, "Alliance->Horde gap should exist in the simulator"
    top = [r for r in arb if r["buy_house"].startswith("Alliance") and r["sell_house"].startswith("Horde")]
    assert top and all(r["route"] == "via Blackwater" for r in top)
    assert all(r["profit_per_unit_g"] > 0 for r in arb)

    d = an.deals(con, cfg, include_thin=True)
    for r in d:
        assert r["profit_after_fees_g"] > 0 and r["discount"] >= cfg.analysis["deal_discount"] - 1e-9
        assert r["confidence"] in ("high", "medium", "low", "thin")

    mv = an.movers(con, cfg, include_thin=True)
    assert all("change" in r for r in mv)
    vol = an.volatile(con, cfg, include_thin=True)
    assert vol and all(r["n_days"] >= 1 for r in vol)

    # noise guard: the one-off legendary never shows up in guarded output
    for fn in (an.deals, an.movers, an.volatile):
        assert all(r["item_id"] != 19019 for r in fn(con, cfg))


def test_raw_parquet_view(simulated):
    con = an.connect(simulated["cfg"])
    n = con.execute("SELECT count(DISTINCT ts) FROM raw_auctions WHERE house_id = 2").fetchone()[0]
    assert n > 100
    assert con.execute("SELECT count(*) FROM latest_auctions").fetchone()[0] > 0
