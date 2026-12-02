# Decisions

Decisions made without asking, with reasons. Newest context first within each section.

## Changes after the probe (2026-12-02)
The probe showed the API differs from the brief (details in `API_NOTES.md`). What changed as a result:
- **House ids are global, and the ruleset in the URL is ignored.** All data is keyed by `house_id` alone; there is no
  `ruleset_id` column in the data tables. Each house is fetched once per run (not once per ruleset: that would be 4×
  the same 150 MB).
- **Market groups instead of rulesets.** Cross-house analysis (arbitrage, `--group` filters) works on "groups":
  one Alliance, one Horde and one Blackwater house that share an economy. The API doesn't expose the grouping or the
  group→ruleset mapping, so it lives in `config.toml [houses]` as an unverified guess. Analysis reads it on every run,
  so correcting it needs no data migration.
- **Two feeds per house.** Stackables only appear in `/commodities` (unit_price), gear only in the main feed (buyout).
  Both are collected as separate snapshot streams (`snapshots.kind`), with their own dedup, Parquet files
  (`data/raw/{house}/…` and `data/raw/{house}/commodities/…`) and sale detection. `item_stats` holds both; an
  item only ever appears in one feed.
- **Raw path is `data/raw/{house}/{ts}.parquet`**, not `data/raw/{ruleset}/{house}/…`. The ruleset level would
  be meaningless, and it would break if the group mapping changed.
- **Poll every 15 minutes** (`:02, :17, :32, :47`) instead of once an hour. `If-Modified-Since` makes unchanged polls a
  ~100-byte 304. Snapshots were published at about :17–:18, so a fixed :07 poll would always be ~50 minutes stale and could
  merge two snapshots if publication drifts. Still one stored snapshot per published update. About 120 requests/hour.
- **Item metadata falls back** to `static-classic1x-eu`, then `static-classic-eu`, for items that 404 in
  `static-forever-eu` (about a third of the AH's items). Vendor prices from fallbacks are labelled unverified.
- **The If-Modified-Since value comes from the last successful fetch**, not the last stored snapshot, so feeds that are
  deduplicated by hash (e.g. the permanently empty houses) still get cheap 304s.
- **Parquet rows are sorted by (item_id, unit_price)**: 19% smaller files.
- **Volume:** a full sweep is about 1.47M listings: 11.5 MB of Parquet and 58k `item_stats` rows. If every house
  publishes hourly, 30 days is about 8 GB of Parquet and about 42M aggregate rows (~4 GB SQLite). That fits easily on this disk.
  Retention keeps it bounded.

## Stack
- **Python 3.12 via uv** (`~/.local/bin/uv`; the system Python is 3.9). Dependencies: httpx, pyarrow, duckdb; pytest for tests. No other runtime deps. Config is parsed with the standard-library `tomllib`.
- **SQLite (WAL) is the system of record** for snapshot metadata, per-item aggregates, sales estimates, item metadata and the fetch log. **DuckDB** attaches it read-only (`sqlite` extension, auto-installed into `~/.duckdb` on first use) and reads the raw Parquet. The `ah` CLI is a thin layer over DuckDB views, so ad-hoc analysis (`ah sql`) uses the same definitions.
- **SQLite tables are plain rowid tables** with unique indexes, not `WITHOUT ROWID`. DuckDB's sqlite scanner only parallelises rowid tables. In a scale test (16M aggregate rows: 14 days × 12 houses × 4,000 items), market-wide commands dropped from 6–11s to 1.3–3s. Item-specific commands such as `price` and `seasonality` take under 0.1s either way, because the item filter is pushed down to the SQLite index. If 30 days of real data makes the market-wide commands slow, the next step is a columnar DuckDB mirror refreshed after each collection.
- **Sync httpx plus a small thread pool** (item metadata only) rather than asyncio. A full sweep (30 snapshot requests, about 150 MB of JSON) takes about 20 s, so async buys nothing.

## Units and conventions
- Prices are stored in **copper** (1g = 100s = 10000c) and are **per unit** in all aggregates. The CLI shows gold.
- Timestamps are unix seconds, UTC. Local-time analysis uses `Europe/Amsterdam` (configurable).
- A snapshot's time `ts` is its `Last-Modified` header when present, otherwise the fetch time. That is the time the data describes, not when we downloaded it.

## Collector
- **Dedup in two layers.** `If-Modified-Since` with the previous `Last-Modified` gives a cheap 304. If a 200 comes back anyway, we compare a SHA-256 of the *auction list only* (sorted by id), so changes in envelope fields such as `_links` don't defeat it.
- **One run fetches all houses one after another.** Each house is logged independently in `fetch_log`; one failure doesn't stop the others. A file lock prevents overlapping runs.
- **Raw Parquet** is zstd-compressed, one file per snapshot: `data/raw/{house}/{YYYYmmddTHHMMSSZ}.parquet` for the main feed and `data/raw/{house}/commodities/…` for commodities. Unknown auction or item keys are kept as JSON strings (`extra`, `item_extra`), so a schema change in the API doesn't lose data.
- **Scheduling:** launchd at :02, :17, :32 and :47 (`[schedule]` in config.toml; see above). If the Mac is asleep, launchd runs the job once on wake.
- **Retries:** exponential backoff with jitter (2s, 4s, 8s … capped at 120s, 5 retries), honouring `Retry-After`. The token is refreshed once on 401. Requests are throttled to 20/s (the Blizzard limit is 100/s).
- **Trailing-slash tolerance:** on a 404 the client retries the path with the trailing slash toggled and remembers which form worked.

## Aggregates
- Per item, house and snapshot: `n_auctions`, `n_buyout_auctions`, `total_qty`, `buyout_qty`, `min_buyout`, `p10`, `median`.
- **p10 and median are quantity-weighted unit prices**: the price at which 10% / 50% of the units on sale could be bought. A 200-stack is 200 data points, not one. For single-listing items this collapses to the min.
- **Market price = median over time of the hourly p10.** Min buyout is too easy to troll or undercut by one copper. p10 reflects the cheap end of real depth, and taking the median across hours removes spikes.
- Items are aggregated by `item_id` only. Gear variants (random suffixes, `bonus_lists`, `modifiers`) share one id, so their prices are mixed. The variant data is kept in raw Parquet (`item_extra`) if variant-level analysis is ever needed.

## Estimated sales
Consecutive snapshots of the same house are diffed by auction id (`src/wow_ah/sales.py`).
- When an auction disappears, look at its **last-seen time-left bucket**. If that bucket guarantees more remaining time than elapsed between the snapshots, the auction can't have expired, so it is counted as **sold** at its buyout.
- If the bucket allows expiry (e.g. `SHORT`, or `MEDIUM` across a gap of more than 30 minutes), it is counted as **ambiguous** and not included in sales. The ambiguous count is stored per item, so it can be inspected.
- Bucket minimums are conservative and configurable (`[sales].bucket_min_minutes`): SHORT 0, MEDIUM 30m, LONG 2h, VERY_LONG 8h. Retail uses VERY_LONG ≥ 12h; classic uses 8h+. With hourly snapshots, everything except SHORT can be classified, and SHORT is only about 4% of listings.
- Commodities: the API reports each seller's posting with its own id, so a partial purchase shows up as a quantity drop on a surviving id. It is counted as sold units at that posting's unit price.
- Bid-only auctions are ignored (they only end at expiry). A quantity drop on a surviving auction counts the difference as sold.
- **Limits:** cancellations look exactly like sales, so trolls who post and cancel inflate volume. Bid wins are missed. After a collection gap (sleep, outage) the elapsed time is large, more disappearances become ambiguous, and sales are under-counted. `sales_windows` records every diffed pair, so coverage hours are known and per-day rates divide by covered hours, not wall-clock.
- In the simulated market (no cancellations) detection has zero false positives and catches most true sales (tested).

## Fees and profit
- All rates live in `config.toml [fees]`, which you should confirm in-game. Defaults are the classic-era values: 5% faction cut, 15% neutral cut, deposits 15% / 75% of vendor price.
- Profit = `sell × (1 − cut[sell house]) − buy − transfer`. **Transfer** applies only for Alliance ↔ Horde: you list on Blackwater at the buy price and your other-faction character buys, so Blackwater's cut is paid on the buy price. Buying from or selling to Blackwater needs no transfer.
- Deposits are refunded on sale, so they are shown as `deposit_at_risk` and not subtracted from profit.
- **Sell price assumptions:** `deals` resells at the 7-day market price. `arbitrage` uses `min(7d market, current lowest listing on the sell house)`, because you have to undercut what is listed now. Profit is capped at the 7-day sales volume on the sell side (`units_resellable_7d`), so buying 500 of something that sells 20 a week doesn't count as profit.

## Noise guards
Defaults live in config.toml `[analysis]`:
- An item is flagged only with ≥ 10 estimated sales in 7 days, ≥ 6 snapshots and ≥ 3 average listings.
- `movers` requires ≥ 5 average listings in both windows.
- Every row shows its sample sizes and a `confidence` of high, medium, low or thin. `--include-thin` disables the guards and labels the rows `thin`.

## Not built
- No web UI, no servers, no Docker.
- No public endpoints and no data redistribution, per Blizzard API terms. `data/` is gitignored.
- No game client interaction of any kind.
