# WoW: Forever auction house tracker

A personal, local collector and analysis toolkit for WoW: Forever (EU) auction houses. It uses only the
official, read-only Battle.net Game Data API. It keeps a rolling 30 days of hourly snapshots and answers
questions like "what's cheap right now?" through the `ah` CLI or Claude Code (see `CLAUDE.md`).

The data is for personal analysis only: no public endpoints, no redistribution (Blizzard API terms).

## Setup

```sh
# 1. Dependencies (uv lives in ~/.local/bin)
~/.local/bin/uv sync

# 2. Credentials: create a client at https://develop.battle.net/access/clients
cp .env.example .env    # fill in BNET_CLIENT_ID and BNET_CLIENT_SECRET; never commit .env

# 3. Verify the API (writes fixtures/probe/, docs/probe_report.*)
.venv/bin/ah probe

# 4. First collection run (about a minute; also loads item metadata)
.venv/bin/ah collect
```

Settings are in `config.toml`: API namespaces, retention days, **auction fees (confirm in-game)**, noise
thresholds and schedule.

## Scheduling (launchd)

```sh
.venv/bin/ah launchd install     # hourly collector at :07, daily retention at 04:23
.venv/bin/ah launchd status
.venv/bin/ah launchd uninstall
```

The plists go to `~/Library/LaunchAgents/com.wow-ah.{collect,retention}.plist`, with a copy in `launchd/`.
launchd output goes to `logs/launchd-*.log`; the app's own logs are `logs/collector.log` and `logs/retention.log`.
If the Mac is asleep at :07, launchd runs the missed job once on wake.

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
.venv/bin/ah arbitrage [--ruleset 1]    # Alliance/Horde/Blackwater gaps after fees
.venv/bin/ah vendor-flips               # buyouts under vendor sell price
.venv/bin/ah movers                     # 24h vs prior 7d, thin markets excluded
.venv/bin/ah volatile                   # intraday swings with real sales volume
.venv/bin/ah sql "SELECT * FROM latest_prices LIMIT 5"
```

Add `--json` to any command for machine-readable output, and `--include-thin` to see results the noise
guards hide (labelled `thin`).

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
data/raw/{ruleset}/{house}/{UTC timestamp}.parquet   raw snapshots (zstd)
docs/API_NOTES.md         what the API actually does (from the probe)
docs/DECISIONS.md         design decisions and the sales-estimation method
fixtures/                 sample API responses used by tests
```
