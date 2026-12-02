# CLAUDE.md: WoW: Forever auction house tracker

## What this is
This is a personal tool. launchd runs `ah collect` every hour at :07. It pulls every EU WoW: Forever auction house
(each ruleset has an Alliance, a Horde and a neutral Blackwater house) from the official Battle.net Game Data
API. It stores raw snapshots as Parquet and per-item aggregates and estimated sales in SQLite, and keeps
30 days. You (Claude) analyse this data when the user asks questions in plain English.

**Hard rules:** read-only official API only. Never touch, automate or read the game client. Data is for the user's
personal use: no public endpoints, no sharing or redistribution. Never print or commit `.env`.

## Running things
Always use the venv binary: `.venv/bin/ah <cmd>` (uv is at `~/.local/bin/uv` if you need `uv sync`).

| command | what it does |
|---|---|
| `ah health [--json]` | freshness per house, gaps, recent errors, launchd state. **Run first.** |
| `ah price <name or id>` | current min/p10/median, 7d/30d market (median hourly p10), est. sales per house |
| `ah seasonality <item> [--ruleset N] [--house N]` | price index and sales/hour by local hour and weekday, with sample sizes |
| `ah deals` | current listings ≥ 25% under the 7d market, resale profit after fees, capped at 7d volume |
| `ah arbitrage [--ruleset N]` | buy on one house, sell on another in the same ruleset, after cuts and Blackwater transfer |
| `ah vendor-flips` | buyouts under vendor sell price |
| `ah movers` | 24h median vs prior 7 days, thin markets excluded |
| `ah volatile` | typical daily low/high and the usual hours, with volume |
| `ah sql "<duckdb sql>" [--json]` | ad-hoc query against the views below |
| `ah collect` / `ah items` / `ah retention` / `ah probe` | collector, item metadata backfill, retention, API probe |

Every analysis command accepts `--json` (use it when you want to post-process results) and `--limit N`. `deals`,
`arbitrage`, `movers` and `volatile` also accept `--include-thin`.

## Where data lives
- `data/ah.db`: SQLite in WAL mode. Collector writes go here; DuckDB attaches it read-only.
- `data/raw/{ruleset_id}/{house_id}/{YYYYmmddTHHMMSSZ}.parquet`: one file per raw snapshot. Columns: auction_id,
  item_id, quantity, bid, buyout (stack totals), unit_price, time_left, item_rand, item_seed, item_extra, extra.
- `config.toml`: fees, noise thresholds, retention, schedule. `docs/API_NOTES.md` covers real API behaviour;
  `docs/DECISIONS.md` covers design and the sales-estimation method.

## Schema (SQLite; prices in copper per unit, 1g = 10000c; timestamps in unix seconds UTC)
- `rulesets(ruleset_id, name)` and `houses(ruleset_id, house_id, name, faction)`, where faction is alliance, horde or neutral.
- `snapshots(snapshot_id, ruleset_id, house_id, kind, ts, fetched_at, last_modified, content_hash, n_auctions, n_items, parquet_path, prev_snapshot_id)`
- `item_stats(snapshot_id, ruleset_id, house_id, ts, item_id, n_auctions, n_buyout_auctions, total_qty, buyout_qty, min_buyout, p10, median)`.
  p10 and median are quantity-weighted unit prices.
- `sales(snapshot_id, ruleset_id, house_id, item_id, window_start, window_end, units_sold, gold_copper, n_auctions_sold, n_ambiguous, units_ambiguous)`
- `sales_windows(snapshot_id, ruleset_id, house_id, window_start, window_end, n_disappeared, n_sold, n_ambiguous, n_no_buyout, n_partial)`.
  It records every diffed pair, so zero-sale hours are distinguishable from gaps.
- `items(item_id, name, quality, class_id, class_name, subclass_id, subclass_name, inventory_type, item_level, required_level, sell_price, purchase_price, is_stackable, max_count, status)`
- `runs` and `fetch_log`: collector bookkeeping.

## DuckDB views (`ah sql`; `src/wow_ah/analysis.py::connect`)
`latest_snapshot`, `latest_prices`, `latest_auctions` (every listing in the newest snapshot per house),
`raw_auctions` (all retained Parquet; large), `hourly_prices`, `sales_hourly`, `seasonality`, `daily_volatility`,
`sales_velocity`, and passthroughs of all tables. Macros: `gold(copper)`, `local_ts(unix)`, `cut_rate(faction)`,
`transfer_rate(buy_faction, sell_faction)`, `deposit_rate(faction)`.

Example queries:
```sql
-- cheapest current Black Lotus listings anywhere
SELECT h.name, gold(unit_price) g, quantity, time_left FROM latest_auctions la
JOIN houses h USING (ruleset_id, house_id) WHERE item_id = 13468 ORDER BY unit_price LIMIT 10;

-- hourly p10 series for one item on one house, local time
SELECT ts_local, gold(p10) p10_g, n_auctions FROM hourly_prices
WHERE item_id = 13468 AND ruleset_id = 1 AND house_id = 2 ORDER BY ts DESC LIMIT 48;

-- top items by gold traded in the last 7 days
SELECT i.name, v.ruleset_id, v.house_id, v.units_7d, gold(v.gold_copper_7d) traded_g
FROM sales_velocity v JOIN items i USING (item_id) ORDER BY v.gold_copper_7d DESC LIMIT 20;

-- profession materials by class (use items.class_name / subclass_name)
SELECT i.subclass_name, count(*) FROM latest_prices lp JOIN items i USING (item_id) GROUP BY 1 ORDER BY 2 DESC;
```

## Noise caveats (read before recommending anything)
- **Estimated sales are inferred**: an auction that vanished while its time-left bucket said it couldn't have
  expired. Cancellations look like sales, bid wins are missed, and collection gaps cause under-counting.
  Treat sales as an order of magnitude, not a ledger.
- **Thin markets lie.** Unique gear with one or two listings produces fake "+400%" moves and fake deals. The
  guards (config `[analysis]`) hide these by default. Rows marked `thin` or `low` are not recommendations.
- **Random-suffix gear** shares an item_id across suffixes, so its prices are mixed.
- **Seasonality needs history.** Hour-of-day needs roughly 7+ days and weekday patterns roughly 3+ weeks. The CLI says when the data is thin.
- **Freshness.** Check `ah health` or the `data as of` header. Data older than 2 hours is stale; say so.
- `deals` assumes resale at the 7d market; `arbitrage` assumes resale at min(7d market, current lowest).
  Neither accounts for the user's own listings moving the market.

## Rules for recommendations
Every recommendation must state:
1. **buy price and sell price** per unit, and where (ruleset and house),
2. **profit after fees**, with the fee assumptions (from config.toml; tell the user these need in-game confirmation
   until they say otherwise), including the Blackwater transfer cut for Alliance↔Horde moves and the deposit at risk,
3. **volume**: estimated units sold per day/7d on the sell side, current listings, and how many units to buy,
4. **confidence** (high/medium/low/thin) with the sample sizes behind it, and the data age.
For full trade-finding, use the `find-trades` skill (`.claude/skills/find-trades/SKILL.md`).

## Development
- Tests: `.venv/bin/python -m pytest -q` (fixtures in `fixtures/`, simulated market in `tests/fakes.py`).
- Keep it simple: one repo, no servers, no Docker. Record design changes in `docs/DECISIONS.md`.
