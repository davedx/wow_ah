"""DuckDB analysis layer over the SQLite aggregates and raw Parquet snapshots.

`connect(cfg)` returns a DuckDB connection with these views (prices in copper per unit, ts in unix seconds):
  houses               house_id, name, faction, group_id, group_label (groups from config.toml [houses])
  rulesets, items, snapshots, item_stats, sales, sales_windows   passthrough of SQLite
  latest_snapshot      newest snapshot per (house, kind)
  latest_prices        item_stats of the newest snapshot per house (both feeds) + names
  latest_auctions      every listing in the newest raw snapshot per house and feed (from Parquet)
  raw_auctions         every listing in every retained raw snapshot (Parquet; large)
  hourly_prices        item_stats with UTC hour bucket and local time
  sales_hourly         estimated sales per snapshot window, with local time and units/hour
  seasonality          hour-of-day x weekday (local tz) price index per item/house
  daily_volatility     per item/house/local day: low, high, swing of p10
  sales_velocity       units and gold sold in the last 24h / 7d / 30d per item/house. units_* are upper bounds;
                       *_low exclude repost suspects (cancel + cheaper relist) and are what the noise guards use
Macros: gold(copper), local_ts(unix), cut_rate(faction), deposit_rate(faction), transfer_rate(buy_faction, sell_faction).

Houses are global ids; a "group" is one connected market (Alliance + Horde + Blackwater). Cross-house
comparisons (arbitrage) only happen within a group.
"""

from __future__ import annotations

import time
from pathlib import Path

import duckdb


def _f(x) -> str:
    return repr(float(x))


def connect(cfg) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    tz = cfg.analysis.get("timezone", "Europe/Amsterdam")
    fees = cfg.fees
    db = str(cfg.db_path)
    if not Path(db).exists():
        raise SystemExit(f"no database at {db}; run `ah collect` first")
    con.execute(f"ATTACH '{db}' AS s (TYPE sqlite, READ_ONLY)")
    con.execute(f"SET TimeZone='{tz}'")
    con.execute(f"""
        CREATE MACRO gold(c) AS round(c / 10000.0, 4);
        CREATE MACRO local_ts(t) AS timezone('{tz}', to_timestamp(t));
        CREATE MACRO cut_rate(f) AS CASE WHEN f = 'neutral' THEN {_f(fees['neutral_ah_cut'])}
                                         ELSE {_f(fees['faction_ah_cut'])} END;
        CREATE MACRO deposit_rate(f) AS CASE WHEN f = 'neutral' THEN {_f(fees['neutral_deposit_rate'])}
                                             ELSE {_f(fees['faction_deposit_rate'])} END;
        CREATE MACRO transfer_rate(a, b) AS CASE WHEN (a = 'alliance' AND b = 'horde') OR (a = 'horde' AND b = 'alliance')
                                                 THEN {_f(fees['neutral_ah_cut'])} ELSE 0.0 END;
    """)
    # Groups are read from config on every connect, so editing config.toml takes effect immediately.
    con.execute("CREATE TABLE house_groups (house_id BIGINT, group_id BIGINT, group_label VARCHAR)")
    rows = [(int(h), int(g["id"]), str(g.get("ruleset", f"group {g['id']}")))
            for g in cfg.raw.get("houses", {}).get("groups", []) for h in g.get("houses", [])]
    if rows:
        con.executemany("INSERT INTO house_groups VALUES (?, ?, ?)", rows)
    con.execute("""
        CREATE VIEW houses AS
        SELECT h.house_id, h.name, h.faction, g.group_id, coalesce(g.group_label, 'ungrouped') AS group_label
        FROM s.houses h LEFT JOIN house_groups g USING (house_id);
        CREATE VIEW rulesets AS SELECT * FROM s.rulesets;
        CREATE VIEW items AS SELECT * FROM s.items;
        CREATE VIEW snapshots AS SELECT * FROM s.snapshots;
        CREATE VIEW item_stats AS SELECT * FROM s.item_stats;
        CREATE VIEW sales AS SELECT * FROM s.sales;
        CREATE VIEW sales_windows AS SELECT * FROM s.sales_windows;

        CREATE VIEW latest_snapshot AS
        SELECT * EXCLUDE (rn) FROM (
            SELECT *, row_number() OVER (PARTITION BY house_id, kind ORDER BY ts DESC, snapshot_id DESC) rn
            FROM s.snapshots) WHERE rn = 1;

        CREATE VIEW latest_prices AS
        SELECT h.group_id, h.group_label, st.house_id, h.name AS house, h.faction, ls.kind, st.item_id,
               i.name AS item, i.quality, st.ts, st.n_auctions, st.total_qty, st.min_buyout, st.p10, st.median,
               i.sell_price AS vendor_price
        FROM s.item_stats st
        JOIN latest_snapshot ls ON ls.snapshot_id = st.snapshot_id
        LEFT JOIN houses h ON h.house_id = st.house_id
        LEFT JOIN s.items i ON i.item_id = st.item_id;

        CREATE VIEW hourly_prices AS
        SELECT house_id, item_id, ts, time_bucket(INTERVAL 1 hour, to_timestamp(ts)) AS hour_utc,
               local_ts(ts) AS ts_local, min_buyout, p10, median, n_auctions, total_qty
        FROM s.item_stats;

        CREATE VIEW sales_hourly AS
        SELECT house_id, kind, item_id, window_start, window_end,
               (window_end - window_start) / 3600.0 AS window_hours, local_ts(window_end) AS end_local,
               units_sold, gold_copper, units_sold / greatest((window_end - window_start) / 3600.0, 0.25) AS units_per_hour,
               n_auctions_sold, n_ambiguous, units_ambiguous
        FROM s.sales;

        CREATE VIEW seasonality AS
        WITH p AS (
            SELECT house_id, item_id, ts, p10,
                   p10 / median(p10) OVER (PARTITION BY house_id, item_id) AS price_index,
                   local_ts(ts) AS lt
            FROM s.item_stats WHERE p10 IS NOT NULL)
        SELECT house_id, item_id, isodow(lt) AS dow, hour(lt) AS hour_local,
               avg(p10) AS avg_p10, avg(price_index) AS avg_price_index,
               count(*) AS n_snapshots, count(DISTINCT lt::DATE) AS n_days
        FROM p GROUP BY ALL;

        CREATE VIEW daily_volatility AS
        SELECT house_id, item_id, local_ts(ts)::DATE AS day_local,
               min(p10) AS low_p10, max(p10) AS high_p10, median(p10) AS med_p10,
               (max(p10) - min(p10)) / median(p10) AS swing, arg_min(hour(local_ts(ts)), p10) AS low_hour,
               arg_max(hour(local_ts(ts)), p10) AS high_hour, count(*) AS n_snapshots, avg(n_auctions) AS avg_listings
        FROM s.item_stats WHERE p10 IS NOT NULL GROUP BY ALL;

        CREATE VIEW sales_velocity AS
        WITH t AS (SELECT max(ts) AS now FROM s.snapshots),
        cov AS (
            SELECT house_id, kind,
                   sum(window_end - window_start) FILTER (WHERE window_end > now - 86400) / 3600.0 AS cov_h_24h,
                   sum(window_end - window_start) FILTER (WHERE window_end > now - 7 * 86400) / 3600.0 AS cov_h_7d,
                   sum(window_end - window_start) / 3600.0 AS cov_h_30d
            FROM s.sales_windows, t WHERE window_end > now - 30 * 86400 GROUP BY ALL)
        SELECT sa.house_id, sa.item_id,
               coalesce(sum(units_sold) FILTER (WHERE window_end > now - 86400), 0) AS units_24h,
               coalesce(sum(units_sold) FILTER (WHERE window_end > now - 7 * 86400), 0) AS units_7d,
               coalesce(sum(units_sold - units_repost_suspect) FILTER (WHERE window_end > now - 7 * 86400), 0) AS units_7d_low,
               sum(units_sold) AS units_30d,
               coalesce(sum(gold_copper) FILTER (WHERE window_end > now - 7 * 86400), 0) AS gold_copper_7d,
               any_value(cov.cov_h_7d) AS covered_hours_7d,
               coalesce(sum(units_sold) FILTER (WHERE window_end > now - 7 * 86400), 0)
                   / greatest(any_value(cov.cov_h_7d), 1) * 24 AS units_per_day_7d,
               coalesce(sum(units_sold - units_repost_suspect) FILTER (WHERE window_end > now - 7 * 86400), 0)
                   / greatest(any_value(cov.cov_h_7d), 1) * 24 AS units_per_day_7d_low
        FROM s.sales sa, t
        LEFT JOIN cov ON cov.house_id = sa.house_id AND cov.kind = sa.kind
        WHERE window_end > now - 30 * 86400
        GROUP BY ALL;
    """)
    _create_parquet_views(con, cfg)
    return con


def _create_parquet_views(con, cfg) -> None:
    data = cfg.data_dir
    latest = con.execute(
        "SELECT house_id, kind, parquet_path, ts FROM latest_snapshot WHERE parquet_path IS NOT NULL AND n_auctions > 0"
    ).fetchall()
    parts = []
    for hid, kind, rel, ts in latest:
        p = data / rel
        if p.exists():
            parts.append(
                f"SELECT {int(hid)} AS house_id, '{kind}' AS kind, {int(ts)} AS ts, "
                f"auction_id, item_id, quantity, bid, buyout, unit_price, time_left FROM read_parquet('{p}')"
            )
    if parts:
        con.execute("CREATE VIEW latest_auctions AS " + " UNION ALL ".join(parts))
    else:
        con.execute(
            "CREATE VIEW latest_auctions AS SELECT NULL::BIGINT house_id, NULL::VARCHAR kind, NULL::BIGINT ts, "
            "NULL::BIGINT auction_id, NULL::BIGINT item_id, NULL::BIGINT quantity, NULL::BIGINT bid, "
            "NULL::BIGINT buyout, NULL::DOUBLE unit_price, NULL::VARCHAR time_left WHERE false"
        )
    raw = data / "raw"
    if raw.exists() and any(raw.rglob("*.parquet")):
        glob = str(raw / "**" / "*.parquet")
        con.execute(f"""
            CREATE VIEW raw_auctions AS
            SELECT CAST(regexp_extract(filename, 'raw/(\\d+)/', 1) AS BIGINT) AS house_id,
                   CASE WHEN regexp_matches(filename, 'raw/\\d+/commodities/') THEN 'commodities'
                        ELSE 'auctions' END AS kind,
                   epoch(strptime(regexp_extract(filename, '(\\d{{8}}T\\d{{6}}Z)\\.parquet$', 1), '%Y%m%dT%H%M%SZ'))::BIGINT AS ts,
                   * EXCLUDE (filename)
            FROM read_parquet('{glob}', filename = true, union_by_name = true)
        """)


# --------------------------------------------------------------------------- helpers

def freshness(con) -> dict:
    row = con.execute(
        "SELECT max(ts), min(ts) FROM snapshots WHERE n_auctions > 0").fetchone()
    now = int(time.time())
    if row[0] is None:
        return {"latest_ts": None, "warning": "no snapshots yet"}
    days = (row[0] - row[1]) / 86400
    out = {"latest_ts": row[0], "age_min": round((now - row[0]) / 60), "history_days": round(days, 2)}
    warn = []
    if now - row[0] > 2 * 3600:
        warn.append(f"data is stale: newest snapshot is {(now - row[0]) / 3600:.1f}h old")
    if days < 7:
        warn.append(f"only {days:.1f} days of history: 7d/30d figures, estimated sales, seasonality and "
                    "volatility are thin")
    out["warning"] = "; ".join(warn) or None
    return out


def resolve_items(con, query: str, limit: int = 8) -> list[tuple[int, str | None]]:
    q = query.strip()
    if q.isdigit():
        row = con.execute("SELECT item_id, name FROM items WHERE item_id = ?", [int(q)]).fetchone()
        return [(int(q), row[1] if row else None)]
    exact = con.execute(
        "SELECT item_id, name FROM items WHERE lower(name) = lower(?) ORDER BY item_id", [q]).fetchall()
    if exact:
        return exact[:limit]
    return con.execute(
        """SELECT i.item_id, i.name FROM items i
           LEFT JOIN (SELECT item_id, sum(n_auctions) n FROM latest_prices GROUP BY 1) l USING (item_id)
           WHERE i.name ILIKE ? ORDER BY coalesce(l.n, 0) DESC, length(i.name) LIMIT ?""",
        [f"%{q}%", limit]).fetchall()


def confidence(n_snap: int, sales_7d: float, min_snap: int, min_sales: int) -> str:
    if n_snap >= min_snap * 4 and sales_7d >= min_sales * 5:
        return "high"
    if n_snap >= min_snap and sales_7d >= min_sales:
        return "medium"
    return "low"


def _market_cte(item_filter: str = "") -> str:
    """Per (house, item): 7d/30d market price (median of per-snapshot p10), sample sizes, sales."""
    return f"""
    t AS (SELECT max(ts) AS now FROM s.snapshots),
    mkt AS (
        SELECT st.house_id, st.item_id,
               median(p10) FILTER (WHERE ts > now - 7 * 86400) AS med7,
               median(p10) AS med30,
               count(*) FILTER (WHERE ts > now - 7 * 86400) AS n_snap7,
               count(*) AS n_snap30,
               avg(n_auctions) FILTER (WHERE ts > now - 7 * 86400) AS avg_listings7
        FROM s.item_stats st, t
        WHERE ts > now - 30 * 86400 AND p10 IS NOT NULL {item_filter}
        GROUP BY ALL),
    vel AS (SELECT * FROM sales_velocity WHERE true {item_filter.replace('st.', '')})
    """


def _rows(con, sql: str, params=None) -> list[dict]:
    cur = con.execute(sql, params or [])
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _guards(cfg) -> tuple[int, int, int]:
    a = cfg.analysis
    return int(a["min_listings"]), int(a["min_snapshots"]), int(a["min_sales_7d"])


def _group_filter(alias: str, group_id: int | None) -> str:
    return "" if group_id is None else f"AND {alias}.group_id = {int(group_id)}"


# --------------------------------------------------------------------------- commands

def price(con, item_ids: list[int], group_id: int | None = None) -> list[dict]:
    ids = ",".join(str(int(i)) for i in item_ids)
    sql = f"""
    WITH {_market_cte(f'AND st.item_id IN ({ids})')}
    SELECT h.group_id AS grp, h.group_label, h.house_id, h.name AS house, h.faction, m.item_id, i.name AS item,
           gold(lp.min_buyout) AS min_g, gold(lp.p10) AS p10_g, gold(lp.median) AS median_g,
           lp.n_auctions AS listings, lp.total_qty AS qty,
           gold(m.med7) AS med7_g, gold(m.med30) AS med30_g, m.n_snap7, m.n_snap30,
           coalesce(v.units_24h, 0) AS sold_24h, coalesce(v.units_7d_low, 0) AS sold_7d_low, coalesce(v.units_7d, 0) AS sold_7d_high,
           round(coalesce(v.units_per_day_7d_low, 0), 1) AS sold_per_day_low, gold(coalesce(v.gold_copper_7d, 0)) AS traded_7d_g_high,
           gold(i.sell_price) AS vendor_g
    FROM mkt m
    JOIN houses h ON h.house_id = m.house_id
    LEFT JOIN latest_prices lp ON lp.house_id = m.house_id AND lp.item_id = m.item_id
    LEFT JOIN vel v ON v.house_id = m.house_id AND v.item_id = m.item_id
    LEFT JOIN s.items i ON i.item_id = m.item_id
    WHERE true {_group_filter('h', group_id)}
    ORDER BY m.item_id, h.group_id, h.house_id
    """
    return _rows(con, sql)


def seasonality(con, item_id: int, group_id: int | None = None, house_id: int | None = None) -> dict:
    iid = int(item_id)
    loc = ""
    if house_id is not None:
        loc += f" AND st.house_id = {int(house_id)}"
    if group_id is not None:
        loc += f" AND st.house_id IN (SELECT house_id FROM houses WHERE group_id = {int(group_id)})"
    base = f"""
    WITH p AS (
        SELECT st.house_id, sn.kind, st.ts, st.p10, local_ts(st.ts) AS lt,
               st.p10 / median(st.p10) OVER (PARTITION BY st.house_id) AS idx
        FROM s.item_stats st JOIN s.snapshots sn ON sn.snapshot_id = st.snapshot_id
        WHERE st.p10 IS NOT NULL AND st.item_id = {iid} {loc}),
    sl AS (
        SELECT local_ts(sw.window_end) AS lt, (sw.window_end - sw.window_start) / 3600.0 AS hrs,
               coalesce(sa.units_sold, 0) AS units
        FROM s.sales_windows sw
        LEFT JOIN s.sales sa ON sa.snapshot_id = sw.snapshot_id AND sa.item_id = {iid}
        WHERE (sw.house_id, sw.kind) IN (SELECT DISTINCT house_id, kind FROM p))
    """
    by_hour = _rows(con, base + """
    , ph AS (SELECT hour(lt) AS hour_local, avg(p10) AS avg_p10, avg(idx) AS idx, count(*) AS n_snapshots,
                    count(DISTINCT lt::DATE) AS n_days FROM p GROUP BY 1),
      sh AS (SELECT hour(lt) AS hour_local, sum(units) / greatest(sum(hrs), 0.25) AS units_per_hour,
                    count(*) AS n_windows FROM sl GROUP BY 1)
    SELECT ph.hour_local, gold(avg_p10) AS avg_p10_g, round(idx, 3) AS price_index,
           round(coalesce(units_per_hour, 0), 2) AS sold_per_hour, n_snapshots, n_days, coalesce(n_windows, 0) AS n_sales_windows
    FROM ph LEFT JOIN sh USING (hour_local) ORDER BY 1""")
    by_dow = _rows(con, base + """
    , pd AS (SELECT isodow(lt) AS dow, avg(p10) AS avg_p10, avg(idx) AS idx, count(*) AS n_snapshots,
                    count(DISTINCT lt::DATE) AS n_days FROM p GROUP BY 1),
      sd AS (SELECT isodow(lt) AS dow, sum(units) / greatest(sum(hrs), 0.25) * 24 AS units_per_day,
                    count(*) AS n_windows FROM sl GROUP BY 1)
    SELECT pd.dow, ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'][pd.dow] AS weekday, gold(avg_p10) AS avg_p10_g,
           round(idx, 3) AS price_index, round(coalesce(units_per_day, 0), 1) AS sold_per_day, n_snapshots, n_days,
           coalesce(n_windows, 0) AS n_sales_windows
    FROM pd LEFT JOIN sd USING (dow) ORDER BY 1""")
    return {"by_hour": by_hour, "by_weekday": by_dow}


def deals(con, cfg, limit: int = 25, include_thin: bool = False, discount: float | None = None,
          group_id: int | None = None) -> list[dict]:
    min_list, min_snap, min_sales = _guards(cfg)
    disc = float(discount if discount is not None else cfg.analysis["deal_discount"])
    guard = "" if include_thin else (
        f"AND m.n_snap7 >= {min_snap} AND coalesce(v.units_7d_low, 0) >= {min_sales} AND m.avg_listings7 >= {min_list}")
    sql = f"""
    WITH {_market_cte()},
    cand AS (
        SELECT la.house_id, h.faction, la.item_id, la.unit_price, la.quantity,
               m.med7, m.n_snap7, m.avg_listings7, coalesce(v.units_7d_low, 0) AS sales7,
               coalesce(v.units_7d, 0) AS sales7_high, coalesce(v.units_per_day_7d_low, 0) AS per_day,
               m.med7 * (1 - cut_rate(h.faction)) AS net_sell
        FROM latest_auctions la
        JOIN mkt m USING (house_id, item_id)
        JOIN houses h USING (house_id)
        LEFT JOIN vel v USING (house_id, item_id)
        WHERE la.unit_price IS NOT NULL AND la.unit_price <= (1 - {disc}) * m.med7 {guard} {_group_filter('h', group_id)})
    SELECT h.group_id AS grp, h.group_label, h.name AS house, c.house_id, c.item_id, i.name AS item, i.quality,
           count(*) AS n_listings, sum(quantity) AS units, gold(min(unit_price)) AS buy_min_g,
           gold(sum(unit_price * quantity) / sum(quantity)) AS buy_avg_g, gold(any_value(med7)) AS sell_ref_g,
           round(1 - sum(unit_price * quantity) / sum(quantity) / any_value(med7), 3) AS discount,
           gold(sum(unit_price * quantity)) AS cost_g,
           gold(sum((net_sell - unit_price) * quantity)) AS profit_all_g,
           least(sum(quantity), any_value(sales7)) AS units_resellable_7d,
           gold(sum((net_sell - unit_price) * quantity) / sum(quantity) * least(sum(quantity), any_value(sales7))) AS profit_after_fees_g,
           gold(any_value(i.sell_price) * deposit_rate(any_value(c.faction)) * sum(quantity)) AS deposit_at_risk_g,
           any_value(sales7) AS sold_7d, any_value(sales7_high) AS sold_7d_high, round(any_value(per_day), 1) AS sold_per_day,
           any_value(n_snap7) AS n_snap7, round(any_value(avg_listings7), 1) AS avg_listings7
    FROM cand c
    JOIN houses h USING (house_id)
    LEFT JOIN s.items i USING (item_id)
    WHERE net_sell > unit_price
    GROUP BY h.group_id, h.group_label, h.name, c.house_id, c.item_id, i.name, i.quality
    ORDER BY profit_after_fees_g DESC
    LIMIT {int(limit)}
    """
    rows = _rows(con, sql)
    for r in rows:
        r["confidence"] = confidence(r["n_snap7"], r["sold_7d"], min_snap, min_sales)
        if r["sold_7d"] < min_sales or r["n_snap7"] < min_snap or (r["avg_listings7"] or 0) < min_list:
            r["confidence"] = "thin"
    return rows


def arbitrage(con, cfg, limit: int = 25, include_thin: bool = False, group_id: int | None = None) -> list[dict]:
    """Buy listings on house A (latest snapshot), sell on house B of the same market group.

    Sell price = min(B's 7d market price, B's current lowest listing): you must undercut what is listed now.
    Alliance<->Horde moves pay the Blackwater cut on the transfer (see fees.py).
    """
    min_list, min_snap, min_sales = _guards(cfg)
    guard = "" if include_thin else (
        f"AND sb.n_snap7 >= {min_snap} AND sb.sales7 >= {min_sales} AND sb.avg_listings7 >= {min_list}")
    sql = f"""
    WITH {_market_cte()},
    sellref AS (
        SELECT m.house_id, h.group_id, h.faction, m.item_id, m.n_snap7, m.avg_listings7,
               coalesce(v.units_7d_low, 0) AS sales7, coalesce(v.units_7d, 0) AS sales7_high,
               coalesce(v.units_per_day_7d_low, 0) AS per_day,
               least(m.med7, coalesce(lp.min_buyout, m.med7)) AS sell_ref
        FROM mkt m
        JOIN houses h USING (house_id)
        LEFT JOIN latest_prices lp USING (house_id, item_id)
        LEFT JOIN vel v USING (house_id, item_id)
        WHERE h.group_id IS NOT NULL),
    cand AS (
        SELECT ha.group_id, la.house_id AS buy_house_id, ha.faction AS buy_faction, sb.house_id AS sell_house_id,
               sb.faction AS sell_faction, la.item_id, la.unit_price, la.quantity, sb.sell_ref, sb.sales7, sb.sales7_high, sb.per_day,
               sb.n_snap7, sb.avg_listings7,
               sb.sell_ref * (1 - cut_rate(sb.faction)) - la.unit_price * (1 + transfer_rate(ha.faction, sb.faction)) AS unit_profit
        FROM latest_auctions la
        JOIN houses ha ON ha.house_id = la.house_id
        JOIN sellref sb ON sb.group_id = ha.group_id AND sb.item_id = la.item_id AND sb.house_id <> la.house_id
        WHERE la.unit_price IS NOT NULL {guard} {_group_filter('ha', group_id)})
    SELECT c.group_id AS grp, any_value(hb.group_label) AS group_label, c.item_id, any_value(i.name) AS item,
           any_value(hb.name) || ' ' || c.buy_house_id AS buy_house, any_value(hs.name) || ' ' || c.sell_house_id AS sell_house,
           CASE WHEN any_value(transfer_rate(buy_faction, sell_faction)) > 0 THEN 'via Blackwater' ELSE 'direct' END AS route,
           count(*) AS n_listings, sum(quantity) AS units, gold(min(unit_price)) AS buy_min_g,
           gold(sum(unit_price * quantity) / sum(quantity)) AS buy_avg_g, gold(any_value(c.sell_ref)) AS sell_g,
           round(any_value(c.sell_ref) / (sum(unit_price * quantity) / sum(quantity)) - 1, 3) AS gross_gap,
           gold(sum(unit_profit * quantity) / sum(quantity)) AS profit_per_unit_g,
           least(sum(quantity), any_value(sales7)) AS units_resellable_7d,
           gold(sum(unit_profit * quantity) / sum(quantity) * least(sum(quantity), any_value(sales7))) AS profit_after_fees_g,
           any_value(sales7) AS sold_7d_sell_house, any_value(sales7_high) AS sold_7d_high_sell_house,
           round(any_value(per_day), 1) AS sold_per_day,
           any_value(n_snap7) AS n_snap7, round(any_value(avg_listings7), 1) AS avg_listings7_sell_house
    FROM cand c
    JOIN houses hb ON hb.house_id = c.buy_house_id
    JOIN houses hs ON hs.house_id = c.sell_house_id
    LEFT JOIN s.items i ON i.item_id = c.item_id
    WHERE unit_profit > 0
    GROUP BY c.group_id, c.item_id, c.buy_house_id, c.sell_house_id
    ORDER BY profit_after_fees_g DESC
    LIMIT {int(limit)}
    """
    rows = _rows(con, sql)
    for r in rows:
        r["confidence"] = confidence(r["n_snap7"], r["sold_7d_sell_house"], min_snap, min_sales)
        if r["sold_7d_sell_house"] < min_sales or r["n_snap7"] < min_snap:
            r["confidence"] = "thin"
    return rows


def vendor_flips(con, cfg, limit: int = 25, group_id: int | None = None) -> list[dict]:
    sql = f"""
    SELECT h.group_id AS grp, h.group_label, h.name AS house, la.house_id, la.item_id, i.name AS item,
           count(*) AS n_listings, sum(la.quantity) AS units,
           gold(min(la.unit_price)) AS buy_min_g, gold(i.sell_price) AS vendor_g,
           gold(sum(la.unit_price * la.quantity)) AS cost_g,
           gold(sum((i.sell_price - la.unit_price) * la.quantity)) AS profit_g,
           round(i.sell_price / min(la.unit_price) - 1, 3) AS margin_best,
           CASE WHEN i.source_ns = '{cfg.api['namespace_static']}' THEN 'forever' ELSE 'UNVERIFIED (' || i.source_ns || ')' END AS vendor_price_source
    FROM latest_auctions la
    JOIN s.items i ON i.item_id = la.item_id
    JOIN houses h ON h.house_id = la.house_id
    WHERE la.unit_price IS NOT NULL AND i.sell_price > 0 AND la.unit_price < i.sell_price {_group_filter('h', group_id)}
    GROUP BY h.group_id, h.group_label, h.name, la.house_id, la.item_id, i.name, i.sell_price, i.source_ns
    ORDER BY profit_g DESC
    LIMIT {int(limit)}
    """
    return _rows(con, sql)


def movers(con, cfg, limit: int = 25, include_thin: bool = False, recent_hours: int = 24,
           group_id: int | None = None) -> list[dict]:
    """Median p10 over the last `recent_hours` vs the 7 days before that."""
    min_list = int(cfg.analysis.get("movers_min_listings", 5))
    _, min_snap, min_sales = _guards(cfg)
    rh = int(recent_hours) * 3600
    guard = "" if include_thin else (
        f"AND n_recent >= {max(min_snap // 2, 2)} AND n_base >= {min_snap} "
        f"AND list_recent >= {min_list} AND list_base >= {min_list} AND coalesce(v.units_7d_low, 0) >= {min_sales}")
    sql = f"""
    WITH t AS (SELECT max(ts) AS now FROM s.snapshots),
    w AS (
        SELECT house_id, item_id,
               median(p10) FILTER (WHERE ts > now - {rh}) AS recent,
               median(p10) FILTER (WHERE ts <= now - {rh} AND ts > now - {rh} - 7 * 86400) AS base,
               count(*) FILTER (WHERE ts > now - {rh}) AS n_recent,
               count(*) FILTER (WHERE ts <= now - {rh} AND ts > now - {rh} - 7 * 86400) AS n_base,
               avg(n_auctions) FILTER (WHERE ts > now - {rh}) AS list_recent,
               avg(n_auctions) FILTER (WHERE ts <= now - {rh} AND ts > now - {rh} - 7 * 86400) AS list_base
        FROM s.item_stats, t WHERE ts > now - {rh} - 7 * 86400 AND p10 IS NOT NULL
        GROUP BY ALL)
    SELECT h.group_id AS grp, h.group_label, h.name AS house, w.house_id, w.item_id, i.name AS item,
           gold(base) AS base_g, gold(recent) AS recent_g, round(recent / base - 1, 3) AS change,
           n_base, n_recent, round(list_base, 1) AS listings_base, round(list_recent, 1) AS listings_recent,
           coalesce(v.units_7d_low, 0) AS sold_7d
    FROM w
    JOIN houses h USING (house_id)
    LEFT JOIN s.items i USING (item_id)
    LEFT JOIN sales_velocity v USING (house_id, item_id)
    WHERE base IS NOT NULL AND recent IS NOT NULL {guard} {_group_filter('h', group_id)}
    ORDER BY abs(recent / base - 1) DESC
    LIMIT {int(limit)}
    """
    rows = _rows(con, sql)
    for r in rows:
        thin = r["listings_base"] < min_list or r["listings_recent"] < min_list or r["sold_7d"] < min_sales
        r["confidence"] = "thin" if thin else confidence(r["n_base"], r["sold_7d"], min_snap, min_sales)
    return rows


def volatile(con, cfg, limit: int = 25, include_thin: bool = False, min_day_snapshots: int = 12,
             group_id: int | None = None) -> list[dict]:
    """Items with big typical intraday swings in p10, and enough sales to trade the swing."""
    min_list, min_snap, min_sales = _guards(cfg)
    guard = "" if include_thin else f"AND coalesce(v.units_7d_low, 0) >= {min_sales} AND d.avg_listings >= {min_list}"
    sql = f"""
    WITH d AS (
        SELECT house_id, item_id, count(*) AS n_days, median(swing) AS med_swing,
               median(low_p10) AS typ_low, median(high_p10) AS typ_high, mode(low_hour) AS usual_low_hour,
               mode(high_hour) AS usual_high_hour, avg(avg_listings) AS avg_listings, sum(n_snapshots) AS n_snapshots
        FROM daily_volatility WHERE n_snapshots >= {int(min_day_snapshots)}
        GROUP BY ALL)
    SELECT h.group_id AS grp, h.group_label, h.name AS house, d.house_id, d.item_id, i.name AS item,
           round(med_swing, 3) AS typical_daily_swing, gold(typ_low) AS typical_low_g, gold(typ_high) AS typical_high_g,
           gold(typ_high * (1 - cut_rate(h.faction)) - typ_low) AS profit_per_unit_after_fees_g,
           usual_low_hour, usual_high_hour, d.n_days, d.n_snapshots, round(d.avg_listings, 1) AS avg_listings,
           coalesce(v.units_7d_low, 0) AS sold_7d, round(coalesce(v.units_per_day_7d_low, 0), 1) AS sold_per_day
    FROM d
    JOIN houses h USING (house_id)
    LEFT JOIN s.items i USING (item_id)
    LEFT JOIN sales_velocity v USING (house_id, item_id)
    WHERE typ_high * (1 - cut_rate(h.faction)) > typ_low {guard} {_group_filter('h', group_id)}
    ORDER BY med_swing * least(coalesce(v.units_per_day_7d_low, 0), 100) DESC
    LIMIT {int(limit)}
    """
    rows = _rows(con, sql)
    for r in rows:
        r["confidence"] = "thin" if r["n_days"] < 3 or r["sold_7d"] < min_sales else (
            "high" if r["n_days"] >= 14 else "medium")
    return rows


def run_sql(con, sql: str) -> list[dict]:
    return _rows(con, sql)
