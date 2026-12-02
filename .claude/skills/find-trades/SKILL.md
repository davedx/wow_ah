---
name: find-trades
description: Find good WoW Forever auction house trades from the local snapshot data. Use when the user asks for good trades, flips, deals, arbitrage, what's cheap, what to buy or sell, or when to sell something.
---

# Find trades

Work from the local data only, using `.venv/bin/ah` from the repo root. Never touch the game client and never share the data.

## 1. Check freshness first
```sh
.venv/bin/ah health
```
- If the newest snapshot for a house is more than 2 hours old, or a house shows an ongoing gap, say so up front. Stale data means current-listing trades (deals, arbitrage, vendor flips) may already be gone. If launchd is not loaded, tell the user (`.venv/bin/ah launchd install`).
- Note how many days of history exist (shown in the `data as of` header). With less than 7 days, seasonality and volatility are thin; with less than 2, movers are meaningless.

## 2. Gather candidates (use `--json` so you can rank)
```sh
.venv/bin/ah deals --json --limit 30
.venv/bin/ah arbitrage --json --limit 30
.venv/bin/ah vendor-flips --json --limit 15
.venv/bin/ah volatile --json --limit 20
```
If the user named a ruleset ("EU PvP"), map it to a market group via the `ruleset` labels in `config.toml [houses]`
(`ah sql "SELECT DISTINCT group_id, group_label FROM houses"`), then pass `--group N` to each command. If the label
is still "unknown", present results per group (large groups 1–2, small groups 4–5) rather than guessing, and ask the
user for one price they can see on their auction house so you can identify their group (see CLAUDE.md).
Ignore rows with confidence `thin`. Only mention `low` rows if nothing better exists, and label them clearly.

## 3. Cross-check each serious candidate
For the top 5–10 candidates by `profit_after_fees_g`:
- `ah price "<item>" --json`: is the 7d market (`med7_g`) close to the 30d one (`med30_g`)? If the item just crashed, the "deal" may be the new normal; check `ah movers --json` for it too.
- `ah seasonality "<item>" --house <sell house id> --json`: the best local hours to sell (high `price_index`, enough `sold_per_hour`) and to buy (low index). Report the sample sizes (`n_days`). If `n_days` < 7, call the timing advice tentative.
- Check that volume supports the size: units to buy ≤ `units_resellable_7d`. If buying them all would take more than about 2 days of sales (`sold_per_day`), recommend a smaller quantity.
- For arbitrage across Alliance↔Horde, remind the user they need a character on each side, and that the move goes through Blackwater (its cut is already in the profit). For routes involving Blackwater, note that the Blackwater→group assignment is less certain than the Alliance/Horde pairing.
- For vendor flips, check the listing: `ah sql "SELECT house_id, gold(unit_price), quantity FROM latest_auctions WHERE item_id = N ORDER BY unit_price"`. If `vendor_price_source` is UNVERIFIED, the vendor price came from a classic namespace; tell the user to confirm it in-game before buying.

## 4. Present a short ranked list (5–8 trades max)
One line or a compact table row per trade:
- **item**, **buy** at X g/unit on <group (ruleset label) / house id + faction> (N units available, cost),
- **sell** at Y g/unit on <group / house> and *when* (local hours/weekday, if seasonality supports it),
- **profit after fees** per unit and in total (state the cut used, plus the Blackwater transfer if any, and the deposit at risk),
- **volume**: est. sold/day on the sell side and current listings,
- **confidence** with sample sizes (snapshots, days, est. sales) and the data age.

End with the caveats that apply: cut and deposit percentages are from a third-party client check (Blizzard hasn't published them); sales are estimates (cancellations look like sales); prices move, so recheck right before buying. Keep it short.
