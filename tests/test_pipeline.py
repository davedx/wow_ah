"""End-to-end: collector over a simulated market, then every analysis command."""

import sqlite3

from wow_ah import analysis as an
from wow_ah.collect import store_snapshot
from wow_ah import db as dbm
from wow_ah.health import health


def test_collector_runs(simulated):
    res = simulated["results"]
    assert all(r["status"] == "ok" for r in res)
    # 3 live houses x 2 feeds + the empty house's 2 feeds on the first run
    assert res[0]["new"] == 8
    # afterwards the empty house's two feeds are deduplicated by content hash every run
    # (a quiet live feed can occasionally be unchanged too)
    assert all(r["new"] + r["unchanged"] == 8 and r["unchanged"] >= 2 for r in res[1:])
    con = sqlite3.connect(simulated["cfg"].db_path)
    assert con.execute("SELECT count(*) FROM snapshots").fetchone()[0] == sum(r["new"] for r in res)
    assert con.execute("SELECT count(*) FROM items WHERE status='ok'").fetchone()[0] == 8
    # classic-only item came from the fallback namespace
    assert con.execute("SELECT source_ns FROM items WHERE item_id=1483").fetchone()[0] == "static-classic1x-eu"
    assert con.execute("SELECT count(DISTINCT faction) FROM houses").fetchone()[0] == 3
    assert dict(con.execute("SELECT ruleset_id, name FROM rulesets").fetchall())[15] == "Roleplay PvP"
    assert con.execute("SELECT group_id FROM houses WHERE house_id=113").fetchone()[0] == 1
    # each house was fetched once per run, not once per ruleset
    calls = simulated["client"].calls
    assert sum(c == "/data/wow/ruleset/1/auctions/110" for c in calls) == len(res)
    assert not any(c.startswith("/data/wow/ruleset/2/auctions/110") for c in calls)
    # stackables live in the commodities feed, gear in the auctions feed
    kinds = dict(con.execute(
        "SELECT st.item_id, sn.kind FROM item_stats st JOIN snapshots sn USING (snapshot_id) GROUP BY 1, 2").fetchall())
    assert kinds[13468] == "commodities" and kinds[1483] == "auctions"


def test_dedup_not_modified_and_hash(simulated):
    col = simulated["collector"]
    col.run()  # picks up the market's last step
    r = col.run()  # nothing changed since -> 304 for every house and feed
    assert r["not_modified"] == 8 and r["new"] == 0
    # same content with a different Last-Modified is still deduplicated by content hash
    m = simulated["market"]
    body = m.body(113, "commodities")
    status, _ = store_snapshot(col.con, simulated["cfg"].data_dir, 113, "commodities", body,
                               last_modified="Wed, 01 Jan 2031 00:00:00 GMT", fetched_at=0)
    assert status == "unchanged"


def test_rebuild_sales_matches_live(simulated):
    from wow_ah.collect import rebuild_sales
    con = simulated["collector"].con
    before = con.execute("SELECT count(*), sum(units_sold), sum(units_repost_suspect) FROM sales").fetchone()
    n = rebuild_sales(con, simulated["cfg"].data_dir, simulated["collector"].buckets)
    after = con.execute("SELECT count(*), sum(units_sold), sum(units_repost_suspect) FROM sales").fetchone()
    assert n > 0 and tuple(before) == tuple(after)


def test_health(simulated):
    h = health(dbm.connect(simulated["cfg"].db_path))
    assert len(h["houses"]) == 8  # 4 houses x 2 feeds
    for x in h["houses"]:
        if x["house_id"] == 112:
            assert x["empty"] and x["gaps"] == []
        else:
            assert x["snapshots_total"] > 100 and not x["empty"]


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
    assert all(r["grp"] == 1 for r in arb)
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
    n = con.execute("SELECT count(DISTINCT ts) FROM raw_auctions WHERE house_id = 113 AND kind = 'commodities'").fetchone()[0]
    assert n > 100
    assert con.execute("SELECT count(DISTINCT kind) FROM latest_auctions").fetchone()[0] == 2
    assert con.execute("SELECT count(*) FROM latest_auctions").fetchone()[0] > 0
