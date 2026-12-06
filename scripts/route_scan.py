"""Validated flip scan for one route, e.g. Alliance 110 -> Blackwater 116.

    .venv/bin/python scripts/route_scan.py [--buy 110] [--sell 116] [--hours 48] [--limit 20] [--margin 0.2]
    .venv/bin/python scripts/route_scan.py --check 3824 249432 ...   # hourly series on the sell house

Unlike `ah arbitrage` (which uses listing-price medians), this prices the sell side from what actually
sold there: the 25th percentile of hourly realized sale prices (over the window and the last 12h, whichever is
lower), capped at the current cheapest listing. It counts only low-bound sales (repost suspects removed) and
requires sales in >= 12 distinct hours. Commodities only, because gear variants make realized prices unreliable.
"""

from __future__ import annotations

import argparse

from wow_ah import analysis as an
from wow_ah.config import load_config

SCAN = """
WITH t AS (SELECT max(ts) now FROM snapshots),
hs AS (SELECT sa.item_id, sa.window_end, sa.units_sold - sa.units_repost_suspect AS u,
              sa.gold_copper / nullif(sa.units_sold, 0) AS px
       FROM sales sa, t WHERE sa.house_id = $sell AND sa.kind = 'commodities' AND sa.window_end > now - $hours * 3600),
real AS (SELECT item_id, sum(u) sold, count(*) FILTER (WHERE u > 0) hrs,
                quantile_cont(px, 0.25) FILTER (WHERE u > 0) q25,
                quantile_cont(px, 0.25) FILTER (WHERE u > 0 AND window_end > (SELECT now FROM t) - 12 * 3600) q25_12h,
                sum(u) FILTER (WHERE window_end > (SELECT now FROM t) - 12 * 3600) sold12
         FROM hs GROUP BY 1 HAVING sum(u) >= 40 AND count(*) FILTER (WHERE u > 0) >= 12),
cur AS (SELECT item_id, min(unit_price) cur_min, sum(quantity) cur_qty FROM latest_auctions WHERE house_id = $sell GROUP BY 1),
ref AS (SELECT r.*, c.cur_qty, least(r.q25, coalesce(r.q25_12h, r.q25), coalesce(c.cur_min, r.q25)) AS sell_px
        FROM real r LEFT JOIN cur c USING (item_id)),
cand AS (SELECT la.item_id, la.unit_price, la.quantity, f.sell_px, f.sold, f.hrs, f.sold12, f.cur_qty,
                f.sell_px * (1 - cut_rate((SELECT faction FROM houses WHERE house_id = $sell))) - la.unit_price AS p
         FROM latest_auctions la JOIN ref f USING (item_id)
         WHERE la.house_id = $buy AND la.kind = 'commodities')
SELECT c.item_id, i.name, sum(quantity) units, gold(min(unit_price)) buy_min,
       gold(sum(unit_price * quantity) / sum(quantity)) buy_avg, gold(any_value(sell_px)) sell_at,
       any_value(sold) sold_window, round(any_value(sold) * 24.0 / $hours) per_day, any_value(hrs) hrs,
       any_value(sold12) sold12, any_value(cur_qty) listed_sell_side,
       gold(sum(p * quantity) / sum(quantity)) profit_unit,
       least(sum(quantity), round(any_value(sold) * 24.0 / $hours)) buy_cap_1day,
       gold(sum(p * quantity) / sum(quantity) * least(sum(quantity), round(any_value(sold) * 24.0 / $hours))) profit_1day
FROM cand c LEFT JOIN items i USING (item_id)
WHERE p > $margin * unit_price
GROUP BY c.item_id, i.name ORDER BY profit_1day DESC LIMIT $limit
"""

SERIES = """
SELECT strftime(local_ts(st.ts), '%a%H') hr, st.min_buyout / 1e4, st.total_qty,
       coalesce(sa.units_sold - sa.units_repost_suspect, 0), sa.gold_copper / nullif(sa.units_sold, 0) / 1e4
FROM item_stats st LEFT JOIN sales sa ON sa.snapshot_id = st.snapshot_id AND sa.item_id = st.item_id
WHERE st.house_id = ? AND st.item_id = ? AND st.ts > (SELECT max(ts) FROM snapshots) - ? * 3600 ORDER BY st.ts
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--buy", type=int, default=110)
    ap.add_argument("--sell", type=int, default=116)
    ap.add_argument("--hours", type=int, default=48)
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--margin", type=float, default=0.2, help="min profit as a fraction of the buy price")
    ap.add_argument("--check", type=int, nargs="*", help="item ids: print hourly sell-side series instead")
    a = ap.parse_args()
    con = an.connect(load_config())
    print(an.freshness(con))
    if a.check:
        for iid in a.check:
            name = con.execute("SELECT name FROM items WHERE item_id = ?", [iid]).fetchone()[0]
            b = con.execute("SELECT min(unit_price) / 1e4, sum(quantity) FROM latest_auctions WHERE house_id = ? AND item_id = ?",
                            [a.buy, iid]).fetchone()
            print(f"== {name} ({iid}) on {a.sell}; buy side {a.buy} now {b[0]} x{b[1]}")
            rows = con.execute(SERIES, [a.sell, iid, min(a.hours, 36)]).fetchall()
            print("  " + " ".join(f"{h}:{m:.3g}/{q}" + (f" s{s}@{p:.3g}" if s else "") for h, m, q, s, p in rows))
        return
    sql = (SCAN.replace("$sell", str(a.sell)).replace("$buy", str(a.buy)).replace("$hours", str(a.hours))
           .replace("$limit", str(a.limit)).replace("$margin", repr(a.margin)))
    from wow_ah.cli import print_table
    print_table(an.run_sql(con, sql))


if __name__ == "__main__":
    main()
