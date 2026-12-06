# Market notes (PvP group 1: Alliance 110, Horde 113, Blackwater 116)

Observations from the data, for future trade-finding sessions. Re-check them as history grows. Dated.

## 2026-12-06 (about 3.9 days of history)
- **Blackwater carries a structural premium over the faction houses; Horde does not.** Median Blackwater/Alliance price
  ratio for liquid commodities: Consumables 1.70×, Projectiles 1.37×, Trade Goods 1.27×, Misc 1.22×, Quest 1.16×.
  Horde/Alliance is about 1.00–1.04×. So the premium isn't Horde demand leaking through; it's a thinner market (15% cut, 5×
  deposits deter sellers) with local buyers (questers around Booty Bay/Gadgetzan). **The binding constraint is Blackwater
  volume, not margin.**
- **Spreads that cleared a >15% after-cut margin on all 5 days so far** (Alliance → Blackwater, daily median p10):
  Dark Iron Bar (+1.0g, ~64/day), Waylaid Crate: Journeyman Ingots (+0.45g, ~140/day), Shadow Oil (+0.37g, ~70/day),
  Thorium Tube (+0.34g, ~100/day), Thorium Widget (+0.23g, ~190/day), Waylaid Crate: Journeyman Fabric (+0.22g),
  Clam Linguine, Swiftstrike Steak, Mithril Casing, Encrypted Twilight Text, Unstable Trigger, Bear Bruscitti,
  Black Dragonscale, Explosive Sheep, Bogling Root. The themes are **engineering parts/explosives and cooked food**.
- **Time of day (tentative, 3–4 samples per hour):** across about 1,170 liquid commodities, Alliance prices run ~4–5% higher
  09:00–18:00 than 23:00–06:00 (local time); Blackwater runs ~10% higher 14:00–18:00 than 00:00–04:00. Alliance gold traded peaks around
  midnight (~21k g/h) with the low at 05:00–08:00 (~11–14k); Blackwater is busiest 14:00–22:00 and quietest 05:00–08:00. Implication:
  buy on Alliance late at night or early morning, list on Blackwater for the afternoon and evening.
- **Blackwater is fragile:** single sellers move it. Examples: a Sewing Machine cancel-and-repost bot faked ~110 sales a day; a
  fire potion dump took the price from 3.10 to 2.00g overnight; a Detect Demon flood took it from 0.45 to 0.30g with listings
  50 → 230. Check the listed quantity, keep batches to about 1 day of real sales, and undercut by 1c.
- **Sweep-and-drift:** cheap crafting mats (threads, Ironfeather, Crystal Vial, Heavy Stone, Gold Power Core…) are bought
  out (≥30% of listed units in an hour) 20+ times in 4 days. Earlier two-cycle patterns (Azerothian Diamond, Powerful Mojo)
  did **not** persist, so don't trade "cycles" without about a week of evidence.
- `items.purchase_price` is a nominal list price (about 4× sell price), **not** proof a vendor sells the item. Ignore it.
- Tools: `scripts/route_scan.py` (validated route scan priced from realized sales) and `scripts/check_groups.py`.
