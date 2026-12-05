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
Consecutive snapshots of the same house and feed are diffed by auction id (`src/wow_ah/sales.py`). If the method
changes, `ah rebuild-sales` recomputes everything from the retained Parquet.
- **Expiry vs sale.** When an auction disappears, look at its last-seen time-left bucket. If the bucket guarantees more
  remaining time than elapsed between the snapshots, it can't have expired. If it could have expired (SHORT, or MEDIUM
  across a gap of more than 30 minutes), it is counted as **ambiguous** and excluded from sales. Bucket minimums are
  conservative and configurable (`[sales].bucket_min_minutes`): SHORT 0, MEDIUM 30m, LONG 2h, VERY_LONG 8h.
- **Commodities fill cheapest-first** (verified: 1305 of 1306 partially bought listings in the first real hour were
  exactly the cheapest surviving listing of their item). So:
  - a quantity drop on a surviving listing is a certain purchase of the difference;
  - a listing that vanished (and couldn't have expired) **while a cheaper listing of the same item survived the whole
    window cannot have been bought**. It is counted as **cancelled** (`units_cancelled`), not sold. That's about 11% of such
    disappearances on the large houses.
- **Same-price relists (added 2026-12-05).** Repost suspects now also include relists at the *same* price, in both
  feeds. A Blackwater seller cancelling and reposting 12–13 Sewing Machines at 6.80g every hour had looked like
  ~110 sales a day, and that led to a bad recommendation. After the fix, about 18% of Alliance and 7% of Blackwater
  commodity "sales" are flagged. Recommendations must use the low estimate.
- **Gear (main feed) repost suspects.** Gear has no fill order, but cancel-and-undercut is common. A "sold" gear
  auction whose exact variant (item_id + bonus lists/modifiers + quantity) appears as a *new, cheaper* listing in the
  same window is counted in `units_repost_suspect`. That's about 30% of gear "sales" on real data. Gear sales are reported as a
  range: **low = units_sold − units_repost_suspect, high = units_sold**. For commodities, low = high, because the
  cheapest-first rule already removed provable cancellations.
- **Noise guards and the resellable-volume cap use the low estimate**; `price` shows both.
- Bid-only auctions are ignored (they only end at expiry).
- **Limits:** commodity cancellations priced at or below the cheapest survivor, and gear cancellations without a
  cheaper repost, still look like sales. Another seller posting the same gear variant cheaper makes a real sale look
  like a suspect (hence a range, not a correction). Listings posted and bought within one window are never seen, so
  fast-moving cheap listings are under-counted. Bid wins are missed. After a collection gap (sleep, outage) more
  disappearances become ambiguous and sales are under-counted. `sales_windows` records every diffed pair, so
  per-day rates divide by covered hours, not wall-clock.
- First real hour (house 110, 15:18 → 16:18 UTC): auctions feed 28.2k disappeared, 9.4k "sold" (2.8k repost suspects),
  18.7k ambiguous. Commodities 29.1k disappeared, 12.4k sold + 463 partial buys, 1.5k cancelled, 15.1k ambiguous.
- Tested on a simulated market with cheapest-first commodity buyers and random cancellations, and on a fixture of two
  real consecutive snapshots (`fixtures/real_pair/`).

## Fees and profit
- **Sources (checked 2026-12-02).** The user asked for fees from Blizzard's own patch notes. The official WoW: Forever
  hotfix notes only cover the **minimum deposit: 1 silver → 1 copper**. Kaivax's November 10 hotfixes contained it; it was pulled on November 12 and
  moved to the November 17 weekly maintenance, and players report it live from November 18. Blizzard has **not** published the sale
  cut or deposit percentages in any official post (hotfix threads November 10 – December 1, the "Choose Your Ruleset" post,
  BlizzCon Forever panel recaps). The configured percentages come from a client check by conquestcapped.com
  (November 13): faction cut 5%, neutral cut 15%; deposit 5% / 20% / 60% of vendor price for 2 / 8 / 24 h listings, ×5 on the
  neutral house. These match the classic-era rules. Update `config.toml [fees]` if Blizzard publishes official values.
- `listing_hours` (default 24) picks which deposit rate is used for `deposit_at_risk`.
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
