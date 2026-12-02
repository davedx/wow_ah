import pytest

from wow_ah import fees as F

FEES = {"faction_ah_cut": 0.05, "neutral_ah_cut": 0.15, "faction_deposit_rate": 0.15, "neutral_deposit_rate": 0.75}


def test_cut_rates():
    assert F.cut_rate(FEES, "alliance") == 0.05
    assert F.cut_rate(FEES, "horde") == 0.05
    assert F.cut_rate(FEES, "neutral") == 0.15


def test_same_house_flip():
    # buy at 80, sell at 100 on a faction house: 95 - 80 = 15
    assert F.flip_profit(FEES, 80, 100, "alliance", "alliance") == pytest.approx(15)


def test_cross_faction_pays_blackwater_on_transfer():
    # buy 100 on Alliance, move through Blackwater (15% of 100), sell 150 on Horde (5% cut)
    assert F.transfer_cost(FEES, "alliance", "horde", 100) == pytest.approx(15)
    assert F.flip_profit(FEES, 100, 150, "alliance", "horde") == pytest.approx(142.5 - 100 - 15)


def test_neutral_routes_need_no_transfer():
    assert F.transfer_cost(FEES, "neutral", "horde", 100) == 0
    assert F.transfer_cost(FEES, "alliance", "neutral", 100) == 0
    assert F.flip_profit(FEES, 100, 150, "alliance", "neutral") == pytest.approx(127.5 - 100)


def test_break_even_is_consistent():
    for bf, sf in [("alliance", "horde"), ("horde", "horde"), ("neutral", "alliance"), ("alliance", "neutral")]:
        b = F.max_buy_price(FEES, 200, bf, sf)
        assert F.flip_profit(FEES, b, 200, bf, sf) == pytest.approx(0, abs=1e-9)


def test_deposit():
    assert F.deposit(FEES, "alliance", 1000, 20) == pytest.approx(3000)
    assert F.deposit(FEES, "neutral", 1000, 1) == pytest.approx(750)
    assert F.deposit(FEES, "horde", None, 5) == 0
    assert F.deposit({**FEES, "min_deposit_copper": 1}, "horde", None, 5) == 1


def test_config_derives_deposit_rates_from_listing_duration(cfg):
    f = cfg.fees
    assert f["listing_hours"] == 24
    assert f["faction_deposit_rate"] == pytest.approx(0.60)
    assert f["neutral_deposit_rate"] == pytest.approx(3.00)  # 5x on the neutral house
    cfg.raw["fees"]["listing_hours"] = 2
    assert cfg.fees["faction_deposit_rate"] == pytest.approx(0.05)
    assert cfg.fees["neutral_deposit_rate"] == pytest.approx(0.25)


def test_sql_macros_match_python(simulated):
    from wow_ah.analysis import connect

    con = connect(simulated["cfg"])
    fees = simulated["cfg"].fees
    for bf, sf in [("alliance", "horde"), ("horde", "neutral"), ("neutral", "alliance"), ("alliance", "alliance")]:
        sql_profit = con.execute(
            "SELECT 150 * (1 - cut_rate(?)) - 100 * (1 + transfer_rate(?, ?))", [sf, bf, sf]).fetchone()[0]
        assert sql_profit == pytest.approx(F.flip_profit(fees, 100, 150, bf, sf))
