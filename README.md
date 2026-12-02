# WoW: Forever auction house tracker

A personal, local collector and analysis toolkit for WoW: Forever (EU) auction houses. It uses only the
official, read-only Battle.net Game Data API. It keeps a rolling 30 days of hourly snapshots of all 15 EU auction
houses (main + commodities feeds) and answers questions like "what's cheap right now?" through the `ah` CLI or
Claude Code (see `CLAUDE.md`). What the API actually does is in `docs/API_NOTES.md`.

The data is for personal analysis only: no public endpoints, no redistribution (Blizzard API terms).

## Setup

```sh
# 1. Dependencies (uv lives in ~/.local/bin)
~/.local/bin/uv sync

# 2. Credentials: create a client at https://develop.battle.net/access/clients
cp .env.example .env    # fill in BNET_CLIENT_ID and BNET_CLIENT_SECRET; never commit .env

# 3. Verify the API (writes fixtures/probe/, docs/probe_report.*)
.venv/bin/ah probe

# 4. First collection run (~20 s for the auctions, then ~15 min loading ~8k items of metadata once)
.venv/bin/ah collect
```

Settings are in `config.toml`: API namespaces, retention days, auction fees, noise thresholds, schedule, and
`[houses]` market groups.

### Fees
`[fees]` is configured from Blizzard's hotfix notes (minimum deposit 1 copper) plus a third-party client check
for the cut and deposit percentages, which Blizzard hasn't published. Sources are in `docs/DECISIONS.md`.

### Which market is which ruleset
Each ruleset (Normal, PvP, Roleplay, Roleplay PvP, later Hardcore) is a separate economy with its own Alliance, Horde
and Blackwater house. The API returns all of them as 15 numbered houses and doesn't label which ruleset each belongs to.
The data shows four populated markets (two large, two small) plus one empty one (probably Hardcore). Analysis works per
market group regardless. The ruleset labels only matter when you ask about a specific ruleset ("EU PvP").
To label your ruleset's group, note the cheapest price of a common item on your auction house (e.g. Black Lotus) and tell
Claude, or compare it yourself with `.venv/bin/ah price "black lotus"`. The groups' prices differ enough to tell them apart.
Then set that group's `ruleset` in `config.toml [houses]`.

## Scheduling (launchd)

```sh
.venv/bin/ah launchd install     # collector at :02/:17/:32/:47 (cheap 304s if unchanged), retention 04:23
.venv/bin/ah launchd status
.venv/bin/ah launchd uninstall
```

The plists go to `~/Library/LaunchAgents/com.wow-ah.{collect,retention}.plist`, with a copy in `launchd/`.
launchd output goes to `logs/launchd-*.log`; the app's own logs are `logs/collector.log` and `logs/retention.log`.
If the Mac is asleep, launchd runs a missed job once on wake. The Mac must be awake (or set to wake) to collect.

## Health

```sh
.venv/bin/ah health          # last successful fetch per house, snapshot counts, gaps, errors, launchd state
.venv/bin/ah health --json
```

## Analysis commands

```sh
.venv/bin/ah price "black lotus"        # current + 7d/30d market per house, volume
.venv/bin/ah seasonality "black lotus"  # by local hour and weekday, with sample sizes
.venv/bin/ah deals                      # listings well under the 7d market, with resale volume
.venv/bin/ah arbitrage [--group 1]      # Alliance/Horde/Blackwater gaps within a market group, after fees
.venv/bin/ah vendor-flips               # buyouts under vendor sell price
.venv/bin/ah movers                     # 24h vs prior 7d, thin markets excluded
.venv/bin/ah volatile                   # intraday swings with real sales volume
.venv/bin/ah sql "SELECT * FROM latest_prices LIMIT 5"
```

Add `--json` to any command for machine-readable output, `--group N` to restrict to one market group, and
`--include-thin` to see results the noise guards hide (labelled `thin`).

## Tests

```sh
.venv/bin/python -m pytest -q
```

The tests run against the saved API fixtures and a simulated market (`tests/fakes.py`) driven through the
real collector. They cover parsing, aggregation, sale detection, retention, fee maths and every analysis command.

## Layout

```
config.toml               settings (fees, thresholds, schedule, retention)
src/wow_ah/               api, probe, collect, parse, aggregate, sales, items, db, retention, health, analysis, cli
data/ah.db                SQLite (WAL): snapshots, item_stats, sales, sales_windows, items, houses, fetch_log, runs
data/raw/{house}/{UTC timestamp}.parquet               raw main-feed snapshots (zstd)
data/raw/{house}/commodities/{UTC timestamp}.parquet   raw commodities snapshots
docs/API_NOTES.md         what the API actually does (from the probe)
docs/DECISIONS.md         design decisions and the sales-estimation method
fixtures/                 sample API responses used by tests
```
