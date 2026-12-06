# WoW: Forever auction house tracker

A small personal tool that tracks the EU auction houses of **WoW: Forever** and helps you find good trades.

Every 15 minutes it checks the official Battle.net API for new auction house snapshots, which Blizzard publishes about
once an hour. It covers all 15 EU houses, and both gear and stackable goods. It keeps the last 30 days on your own
machine. You can then ask questions such as "what's cheap right now?", "when is the best time to sell Black Lotus?" or
"what can I buy on Alliance and sell on Blackwater for a profit?", either with the `ah` command-line tool or in plain
English through [Claude Code](https://claude.com/claude-code). `CLAUDE.md` tells Claude how to use the data.

It only reads the official, read-only Game Data API. It never touches or automates the game client. The collected
data is for your own use: Blizzard's API terms don't allow republishing it.

## Requirements

- **macOS** for the built-in scheduler, which uses launchd. The collector and analysis also run on Linux, but you'll
  have to schedule `ah collect` yourself, for example with cron.
- **Python 3.12+** and **[uv](https://docs.astral.sh/uv/)**, which installs Python for you if needed.
- A free **Battle.net API client** (see step 2).
- Disk space: about 0.5 GB per day of history, so roughly 15 GB at the default 30-day retention.

## Setup

### 1. Install

```sh
git clone git@github.com:davedx/wow_ah.git
cd wow_ah

# Install uv if you don't have it yet
curl -LsSf https://astral.sh/uv/install.sh | sh

uv sync          # creates .venv/ and installs the `ah` command into it
```

All commands below run the tool from the project's virtualenv: `.venv/bin/ah`.

### 2. Add your Battle.net API credentials

1. Go to <https://develop.battle.net/access/clients> and log in with your Battle.net account.
2. Create a client. You can use any name, and the redirect URL isn't used.
3. Copy the example file and paste in your **Client ID** and **Client Secret**:

```sh
cp .env.example .env
open -e .env     # or any editor
```

`.env` is git-ignored. Never commit it or share it.

### 3. Check that it works

```sh
.venv/bin/ah probe      # optional: tests your credentials and the API, writes docs/probe_report.md
.venv/bin/ah collect    # first real collection
```

The first `collect` takes about 20 seconds for the auctions. It then spends about 15 minutes, once only, downloading
names and details for roughly 8,000 items. Later runs take seconds, or less than a second when nothing has changed.

### 4. Collect automatically

```sh
.venv/bin/ah launchd install     # collect at :02, :17, :32, :47 every hour; clean up old data daily at 04:23
.venv/bin/ah launchd status
.venv/bin/ah launchd uninstall   # to stop
```

This writes two plists to `~/Library/LaunchAgents/`, plus a copy in `launchd/` for reference. The Mac has to be awake
to collect. If it was asleep at a scheduled time, launchd runs the job once when it wakes. If you move the project
folder, run `launchd install` again.

### 5. Check on it

```sh
.venv/bin/ah health     # data age per house, gaps, recent errors, scheduler state
```

The data is fresh if the newest snapshot is under 2 hours old.

### 6. Tell it which market is yours (optional)

Each ruleset (Normal, PvP, Roleplay, …) is a separate economy with its own Alliance, Horde and Blackwater (neutral)
auction house. The API lists them as 15 numbered houses without saying which ruleset each belongs to, so
`config.toml` groups them into **market groups** of three. Group 1 has been confirmed as PvP. The other groups are
labelled "unknown".

To find your group, check the cheapest price of a common item on your auction house in game, such as Black Lotus.
Then run:

```sh
.venv/bin/ah price "black lotus"
```

and find the house with that price. Set that group's `ruleset` label in `config.toml` under `[houses]`. You can also
tell Claude the in-game price and it will do this for you.

## Using it

```sh
.venv/bin/ah price "black lotus"        # current price and 7/30-day market price per house, estimated sales
.venv/bin/ah seasonality "black lotus"  # cheapest/priciest hours of the day and days of the week
.venv/bin/ah deals                      # listings well below their usual price, with resale profit after fees
.venv/bin/ah arbitrage --group 1        # buy on one house, sell on another in the same market group
.venv/bin/ah vendor-flips               # items listed below what a vendor pays for them
.venv/bin/ah movers                     # biggest price changes today vs the last week
.venv/bin/ah volatile                   # items whose price swings a lot during the day
.venv/bin/ah sql "SELECT * FROM latest_prices LIMIT 5"   # your own queries (DuckDB SQL)
```

Useful options: `--group N` limits results to one market group, `--limit N` sets how many rows to show, `--json`
gives machine-readable output, and `--include-thin` also shows results from markets with very few listings.

**With Claude Code:** open the project folder in Claude Code and ask things like *"any good flips on Alliance PvP
today?"* or *"when should I sell my Arcanite Bars?"*. `CLAUDE.md` and `.claude/skills/find-trades/` tell Claude how to
query the data and what caveats to mention.

### Things to know about the numbers

- **Sales are estimates.** The API shows listings, not sales. A sale is inferred when a listing disappears before it
  could have expired. Treat sales numbers as an order of magnitude, not exact counts. Gear sales are shown as a range.
- **Thin markets mislead.** An item with one or two listings can show fake "+400%" moves. These are hidden by default.
- **Fees** are set in `config.toml [fees]`: a 5% cut on Alliance and Horde houses and a 15% cut on Blackwater. Blizzard
  hasn't published official percentages, so these come from a community check. Sources are in `docs/DECISIONS.md`.

## Configuration

Everything is in `config.toml`, with comments: collection schedule, retention (30 days), auction house fees,
noise thresholds, your timezone (`[analysis] timezone`), and market groups.

## Where things live

```
config.toml          settings
.env                 your API credentials (not in git)
src/wow_ah/          the code (collector, analysis, CLI)
scripts/             one-off analysis scripts
data/ah.db           SQLite database: prices, sales estimates, item info (not in git)
data/raw/            raw snapshots as Parquet files, one per house per hour (not in git)
logs/                collector and scheduler logs (not in git)
docs/API_NOTES.md    how the Blizzard API actually behaves
docs/DECISIONS.md    design decisions and how sales are estimated
docs/MARKET_NOTES.md observations about the markets so far
fixtures/, tests/    sample API responses and the test suite
```

## Development

```sh
uv sync                          # includes pytest
.venv/bin/python -m pytest -q
```

The tests use saved API responses and a simulated market, so they need neither credentials nor network access.
After changing how sales are estimated, run `.venv/bin/ah rebuild-sales` to recompute them from the stored snapshots.
