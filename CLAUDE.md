# CLAUDE.md: WoW: Forever auction house tracker

## What this is
This is a personal tool. launchd runs `ah collect` at :02/:17/:32/:47 (unchanged feeds return a cheap 304;
snapshots are published about hourly at ~:17). It pulls all 15 EU WoW: Forever auction houses from the official
Battle.net Game Data API, each with two feeds: `auctions` (gear) and `commodities` (all stackables). It stores raw
snapshots as Parquet and per-item aggregates and estimated sales in SQLite, and keeps 30 days. You (Claude) analyse
this data when the user asks questions in plain English.

**Houses and groups (read `docs/API_NOTES.md`):** house ids (110–125) are global; the API ignores the ruleset in the
URL. Each ruleset is its own economy (official Blizzard wording), so a **market group** is one ruleset's Alliance,
Horde and Blackwater house. Groups live in `config.toml [houses]`. Groups 1–2 are large, 4–5 small, and 3 is empty
(probably Hardcore, not launched yet). The API doesn't say which group is which ruleset, so the `ruleset` labels stay
"unknown" until the user tells you. When the user says "EU PvP" and no group is labelled PvP, show results per group
and ask for one in-game price to identify theirs. To identify: if they give you a price seen on their AH (e.g.
"Black Lotus cheapest 18.6g on Alliance"), run `ah price "<item>"` and match it to the house with that min/p10. Then
set that group's `ruleset` label in config.toml and tell them.

**Hard rules:** read-only official API only. Never touch, automate or read the game client. Data is for the user's
personal use: no public endpoints, no sharing or redistribution. Never print or commit `.env`.

## Running things
Always use the venv binary: `.venv/bin/ah <cmd>` (uv is at `~/.local/bin/uv` if you need `uv sync`).

| command | what it does |
|---|---|
| `ah health [--json]` | freshness per house, gaps, recent errors, launchd state. **Run first.** |
| `ah price <name or id>` | current min/p10/median, 7d/30d market (median hourly p10), est. sales per house |
| `ah seasonality <item> [--group N] [--house N]` | price index and sales/hour by local hour and weekday, with sample sizes |
| `ah deals` | current listings ≥ 25% under the 7d market, resale profit after fees, capped at 7d volume |
| `ah arbitrage [--group N]` | buy on one house, sell on another in the same market group, after cuts and Blackwater transfer |
| `ah vendor-flips` | buyouts under vendor sell price (`vendor_price_source` UNVERIFIED = classic-namespace price) |
| `ah movers` | 24h median vs prior 7 days, thin markets excluded |
| `ah volatile` | typical daily low/high and the usual hours, with volume |
| `ah sql "<duckdb sql>" [--json]` | ad-hoc query against the views below |
| `ah collect` / `ah items` / `ah retention` / `ah probe` | collector, item metadata backfill, retention, API probe |
| `ah rebuild-sales` | recompute all sales estimates from retained Parquet (after changing the method) |

Every analysis command accepts `--json` (use it when you want to post-process results), `--limit N` and `--group N`.
`deals`, `arbitrage`, `movers` and `volatile` also accept `--include-thin`.

## Where data lives
- `data/ah.db`: SQLite in WAL mode. Collector writes go here; DuckDB attaches it read-only.
- `data/raw/{house_id}/{YYYYmmddTHHMMSSZ}.parquet` (main feed) and `data/raw/{house_id}/commodities/…` (commodities):
  one file per raw snapshot, sorted by item and price. Columns: auction_id, item_id, quantity, bid, buyout (total),
  unit_price, time_left, item_rand, item_seed, item_extra (JSON: context/modifiers/bonus_lists), extra.
- `config.toml`: fees, market groups, noise thresholds, retention, schedule. `docs/API_NOTES.md` covers real API
  behaviour; `docs/DECISIONS.md` covers design and the sales-estimation method.

## Schema (SQLite; prices in copper per unit, 1g = 10000c; timestamps in unix seconds UTC)
- `rulesets(ruleset_id, name)`: informational only (1 PvP, 2 Normal, 3 Roleplay, 15 Roleplay PvP).
- `houses(house_id, name, faction, group_id, group_label)`: faction is alliance, horde or neutral. In DuckDB the `houses` view
  takes the group columns from config.toml, so always join via the view.
- `snapshots(snapshot_id, house_id, kind, ts, fetched_at, last_modified, content_hash, n_auctions, n_items, parquet_path, prev_snapshot_id)`,
  where kind is auctions or commodities.
- `item_stats(snapshot_id, house_id, ts, item_id, n_auctions, n_buyout_auctions, total_qty, buyout_qty, min_buyout, p10, median)`.
  p10 and median are quantity-weighted unit prices. Join `snapshots` for `kind`.
- `sales(snapshot_id, house_id, kind, item_id, window_start, window_end, units_sold, gold_copper, n_auctions_sold, n_ambiguous, units_ambiguous, units_repost_suspect, units_cancelled)`.
  units_sold is the upper bound; units_sold − units_repost_suspect is the lower bound (gear only; 0 for commodities).
- `sales_windows(snapshot_id, house_id, kind, window_start, window_end, n_disappeared, n_sold, n_ambiguous, n_no_buyout, n_partial, n_repost_suspect, n_cancelled)`.
  It records every diffed pair, so zero-sale hours are distinguishable from gaps.
- `items(item_id, name, quality, class_id, class_name, subclass_id, subclass_name, inventory_type, item_level, required_level, sell_price, purchase_price, is_stackable, max_count, status, source_ns)`.
  `source_ns` other than `static-forever-eu` means the metadata (incl. vendor price) came from a classic namespace and is unverified.
- `runs` and `fetch_log`: collector bookkeeping.

## DuckDB views (`ah sql`; `src/wow_ah/analysis.py::connect`)
`latest_snapshot`, `latest_prices`, `latest_auctions` (every listing in the newest snapshot per house),
`raw_auctions` (all retained Parquet; large), `hourly_prices`, `sales_hourly`, `seasonality`, `daily_volatility`,
`sales_velocity`, and passthroughs of all tables. Macros: `gold(copper)`, `local_ts(unix)`, `cut_rate(faction)`,
`transfer_rate(buy_faction, sell_faction)`, `deposit_rate(faction)`.

Example queries:
```sql
-- cheapest current Black Lotus listings anywhere
SELECT h.group_id, h.house_id, h.name, gold(unit_price) g, quantity, time_left FROM latest_auctions la
JOIN houses h USING (house_id) WHERE item_id = 13468 ORDER BY unit_price LIMIT 10;

-- hourly p10 series for one item on one house, local time
SELECT ts_local, gold(p10) p10_g, n_auctions FROM hourly_prices
WHERE item_id = 13468 AND house_id = 110 ORDER BY ts DESC LIMIT 48;

-- top items by gold traded in the last 7 days (units_7d_low..units_7d is the sales range)
SELECT i.name, v.house_id, v.units_7d_low, v.units_7d, gold(v.gold_copper_7d) traded_g
FROM sales_velocity v JOIN items i USING (item_id) ORDER BY v.gold_copper_7d DESC LIMIT 20;

-- profession materials by class (use items.class_name / subclass_name)
SELECT i.subclass_name, count(*) FROM latest_prices lp JOIN items i USING (item_id) GROUP BY 1 ORDER BY 2 DESC;
```

## Noise caveats (read before recommending anything)
- **Estimated sales are inferred** from vanished listings (`docs/DECISIONS.md`, "Estimated sales"). Commodities use a
  cheapest-first rule that removes provable cancellations. Gear sales are a **range**: `sold_7d_low` (excluding
  cancel-and-cheaper-repost suspects) to `sold_7d_high`; quote the range. Guards and volume caps use the low end.
  Listings bought within one hour of posting are never seen, and collection gaps under-count. Treat sales as an
  order of magnitude, not a ledger.
- **Thin markets lie.** Unique gear with one or two listings produces fake "+400%" moves and fake deals. The
  guards (config `[analysis]`) hide these by default. Rows marked `thin` or `low` are not recommendations.
- **Gear variants** (bonus lists, modifiers, suffixes) share an item_id, so gear prices are mixed across variants.
- **Grouping**: group 1 (PvP: 110/113/116) is fully confirmed in-game. For other groups, the Alliance/Horde pairs are
  supported by prices but the Blackwater assignment is less certain; mention this for their Blackwater routes.
- **PvP is one faction per account** (Blizzard's ruleset rules). The user plays Alliance on PvP, so their usable houses
  are Alliance 110 and Blackwater 116. Don't recommend Horde-side or Alliance↔Horde trades on PvP.
- **Seasonality needs history.** Hour-of-day needs roughly 7+ days and weekday patterns roughly 3+ weeks. The CLI says when the data is thin.
- **Freshness.** Check `ah health` or the `data as of` header. Data older than 2 hours is stale; say so.
- `deals` assumes resale at the 7d market; `arbitrage` assumes resale at min(7d market, current lowest).
  Neither accounts for the user's own listings moving the market.

## Rules for recommendations
Every recommendation must state:
1. **buy price and sell price** per unit, and where (market group + its ruleset label, and house id/name),
2. **profit after fees**, with the fee assumptions (from config.toml: 5% faction / 15% Blackwater cut, from a
   third-party client check because Blizzard hasn't published official percentages), including the Blackwater transfer
   cut for Alliance↔Horde moves and the deposit at risk,
3. **volume**: estimated units sold per day/7d on the sell side, current listings, and how many units to buy,
4. **confidence** (high/medium/low/thin) with the sample sizes behind it, and the data age.
For full trade-finding, use the `find-trades` skill (`.claude/skills/find-trades/SKILL.md`).
For the user's main route (Alliance 110 → Blackwater 116), prefer `.venv/bin/python scripts/route_scan.py`: it prices
the sell side from realized sales, not listings (`--check <item ids>` prints hourly series). Market observations so
far are in `docs/MARKET_NOTES.md`; read them and add new dated findings there.

## Development
- Tests: `.venv/bin/python -m pytest -q` (fixtures in `fixtures/`, simulated market in `tests/fakes.py`).
- Keep it simple: one repo, no servers, no Docker. Record design changes in `docs/DECISIONS.md`.
