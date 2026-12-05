# WoW: Forever API notes (observed)

Verified by `ah probe` on **2026-12-02 15:52 UTC**, then the first collector runs. Raw report:
`docs/probe_report.json` / `docs/probe_report.md`. Samples: `fixtures/probe/` (snapshots truncated to 150
auctions). Full responses: `data/probe/*.json.gz` (gitignored).

## Auth and hosts
- OAuth client credentials at `https://oauth.battle.net/token` work. API host: `https://eu.api.blizzard.com`.
- No rate-limit headers are returned (no `x-ratelimit-*`). We assume the standard 100 req/s and 36,000 req/h per client and throttle to 20 req/s.
- **`If-Modified-Since` works on snapshot endpoints**, returning `304` with an empty body. `Last-Modified` is present on snapshot responses. There is no `ETag` or `Cache-Control`.

## Namespaces
| namespace | works | notes |
|---|---|---|
| `dynamic-forever-eu` | yes | rulesets and auctions |
| `static-forever-eu` | yes | items, item classes, media, search. Links resolve to a versioned namespace, `static-1.60.1_70399-forever-eu`. |
| `static-classic1x-eu`, `static-classic-eu` | yes | contain older items that **404 in `static-forever-eu`** (e.g. 1483 Face Smasher, 3199 Battle Slayer) |
| `static-eu` (retail) | yes | also has old items, but with retail item levels/prices (squished), so **not** used |

The ruleset index lives in the dynamic namespace; it 404s in `static-forever-eu`. There are no realms:
`/data/wow/realm/index` and `/data/wow/connected-realm/index` both 404 in `dynamic-forever-eu`.

## Rulesets
`GET /data/wow/ruleset/index` returns ids only, no names:
`{"rulesets": [{"key": {...}, "id": 1}, {"id": 15}, {"id": 3}, {"id": 2}]}`.
Names come from `GET /data/wow/ruleset/{id}`: `{"id": 1, "name": "PvP", "auctions": {"href": ".../ruleset/1/auctions/"}, "status": {"type": "UP"}}`.

| id | name |
|---|---|
| 1 | PvP |
| 2 | Normal |
| 3 | Roleplay |
| 15 | Roleplay PvP |

These match the brief.

## Auction houses: DIFFERENT FROM THE BRIEF
- `GET /data/wow/ruleset/{id}/auctions/` returns `{"auctions": [{"key", "name", "id"}, ...]}`. **The trailing slash is not
  required**: with and without it both return 200 for all four rulesets. The client still retries the other form on any 404.
- **Every ruleset lists the same 15 houses, and the ruleset in the path is ignored.** `/ruleset/1/auctions/110` and
  `/ruleset/2/auctions/110` return the same auction list (identical sorted-content hash for most houses; where they
  differ, it is by 1–2 auctions, from fetch timing). The only difference is `_links`. **House ids are global**, so we fetch each house once
  per run, via ruleset 1 (`[collector] fetch_via_ruleset`).
- There are **15 houses, not 3 per ruleset**:

| ids | names | size (2026-12-02) |
|---|---|---|
| 110, 111 | Alliance Auction House | ~173k auctions + ~120k commodity listings each |
| 113, 114 | Horde Auction House | ~185k / ~164k + ~138k / ~119k |
| 116, 117 | Blackwater Auction House | ~22k + ~31k each |
| 112, 115, 118 | Alliance / Horde / Blackwater | **always empty** (snapshot has no `auctions` key) |
| 119, 120, 121 | Alliance / Horde / Blackwater | 25k / 15k / 0.6k |
| 123, 124, 125 | Alliance / Horde / Blackwater | 19k / 18k / 0.5k (id 122 is absent) |

- **What Blizzard says officially** (["Choose Your Ruleset"](https://news.blizzard.com/en-us/article/24302070/) and the
  BlizzCon Forever Deep Dive recap): rulesets are Normal, PvP, Roleplay, Roleplay PvP and Hardcore ("available sometime
  after launch"). "Each ruleset functions more like its own large ecosystem than a single traditional realm", and Hardcore
  "will remain a fully enclosed ecosystem". So **each ruleset is a separate economy with its own Alliance, Horde and
  neutral house**. Four live rulesets give four populated A/H/B triples, and the always-empty triple 112/115/118 is most
  likely Hardcore (inference, not stated by Blizzard).
- **The API does not say which houses form one connected market (A + H + Blackwater) or which ruleset each
  market is.** Auction ids come from one global counter (no collisions between houses, all in one id range). Comparing
  commodity prices between houses doesn't cleanly separate them either. `config.toml [houses]` therefore *guesses*
  from the id layout: groups {110,113,116}, {111,114,117}, {112,115,118}, {119,120,121}, {123,124,125}. To label a group, match
  one price the user sees on their own auction house against `ah price`, then set its `ruleset` label.
  **Group 1 (110/113/116) = PvP**, confirmed 2026-12-02: the user saw Black Lotus at 18g 55s 99c with 417 available on
  their Alliance PvP auction house. House 110's snapshot an hour earlier showed 18g 60s 98c with 426; house 111 was at 16.0g
  and the small Alliance houses at about 9g. Group 2 is therefore probably Normal, and groups 4–5 Roleplay / Roleplay PvP
  (unconfirmed).
- **Blackwater 116 = PvP neutral house**, confirmed 2026-12-03 at the Booty Bay auctioneer. The user saw Sewing Machine at
  6g 80s 4c, exactly house 116's cheapest listing in the 17:17 snapshot (68,004c); house 117 was at 6g 30s. Goblin Rocket
  Fuel was 22s 60c in-game versus 22s 59c in the snapshot. This also confirms that the in-game neutral goblin auction house is
  the API's "Blackwater Auction House". So group 1 = {110, 113, 116} is fully confirmed.
- **Time-series check, 2026-12-05** (68 hourly snapshots over about 3.1 days; `scripts/check_groups.py`). Liquid commodities
  only, compared per house pair:
  - *Hourly* p10 return correlations are about 0 for every pair (|r| ≤ 0.02): hourly moves are dominated by individual
    listings appearing and selling, so this measure can't separate houses.
  - **6-hour-block median return correlation** does separate them. Blackwater 116 co-moves with 110/113 (0.10/0.13) versus
    ≤0.05 for all others, which matches the in-game confirmation, so the method is validated. **Blackwater 117 co-moves with 111/114
    (0.105/0.092) versus ≤0.045 for all others → group 2 = {111, 114, 117} supported.** Blackwater 121 co-moves most
    with 119 (0.104, next 0.076) → group 4 weakly supported. Blackwater 125 is too thin (about 95 items) for co-movement
    (all |r| ≤ 0.06), but its cross-item price structure is closest to 124 (dispersion 0.90 versus ≥0.96) → group 5 weakly
    supported.
  - **Alliance/Horde pairs** by cross-item log-price dispersion (lower = more alike): 110↔113 0.53 (versus 110↔114 0.60);
    111↔114 0.59 (versus 111↔113 0.63); 123↔124 0.62 (versus 123↔120 0.73); leaving 119↔120 (0.70, a tie with 119↔124).
    Large-market A/H houses all co-move about equally at 6h (~0.09–0.13), presumably server-wide demand cycles.
  - **Verdict:** nothing contradicts `config.toml [houses]`. Groups 1 (in-game) and 2 (co-movement) are solid; the small
    groups 4–5 are consistent but weakly evidenced. Re-run the script after a few weeks of data for a stronger read.
- **Evidence for the grouping (first snapshot, 2026-12-02 15:18 UTC):** comparing commodities worth over 1g with at least 20 units listed,
  the closest pairs of houses by median |log price ratio| are **110↔113 (0.088)** and **111↔114 (0.085)**. Cross pairings
  such as 110↔114 come out at 0.135 or more. Black Lotus: 110/113/116 all at 18.5–19.0g, 111/114/117 at 14.8–15.7g. So the
  Alliance/Horde pairs of the two large groups look right. The Blackwater assignment is weakly supported (116 is closest
  to 110/113; 117 shows no clear preference), and so are the small groups. Re-run the same check with a few days
  of data (time-series correlation of hourly p10 will be much stronger).

## Snapshot endpoints
`GET /data/wow/ruleset/{id}/auctions/{house}`: gear and other **non-stackable** items.
```json
{"_links": {...}, "id": 110, "name": "Alliance Auction House",
 "commodities": {"href": ".../auctions/110/commodities"}, "ruleset": {"href": ".../ruleset/1"},
 "auctions": [{"id": 388478630, "item": {"id": 1483, "context": 1, "modifiers": [{"type": 28, "value": 5249}],
               "bonus_lists": [12723]}, "buyout": 44998, "bid": 30000, "quantity": 1, "time_left": "LONG"}]}
```
- `quantity` is always 1 in this feed. `buyout` is copper. `bid` appears on under 1% of auctions, and about 30 per house have no buyout.
- `item` may carry `context`, `modifiers` (only type 28 seen) and `bonus_lists`, retail-style. These are kept in Parquet
  `item_extra`. Prices are aggregated per `item_id` only.
- Empty houses omit the `auctions` key entirely.

`GET /data/wow/ruleset/{id}/auctions/{house}/commodities`: **a separate feed, and it is where all stackables live**
(herbs, ore, cloth, consumables …). It has zero item overlap with the main feed and its own auction ids.
```json
{"_links": {...}, "auctions": [{"id": 383860963, "item": {"id": 11083}, "quantity": 13, "unit_price": 539, "time_left": "LONG"}]}
```
- Per-unit `unit_price` (copper), no `bid`, no `buyout`.
- The retail-style `/data/wow/auctions/commodities` 404s.

Both feeds:
- `time_left` ∈ SHORT / MEDIUM / LONG / VERY_LONG. LONG dominates (about 65%).
- Item ids include modern ones (e.g. 277499 "Scroll of Greater Cryoblast", 248691).
- Sizes: 17–19 MB JSON for the large houses' main feed and 10–12 MB for their commodities. A full sweep of 30 requests takes about 20 s.
- `Last-Modified` at the probe was 15:17:36–15:18:06 UTC for all houses. Houses are published within a minute of each other, roughly hourly.
  The collector polls every 15 minutes (cheap 304s) so publication-time drift doesn't cost snapshots.

## Market mechanics inferred from the data
- **Commodities fill cheapest-first.** In the first real hour, 1305 of 1306 commodity listings with a reduced `quantity`
  were exactly the cheapest surviving listing of their item. A purchase consumes listings from the cheapest up,
  and partially consumes the last one. Listing ids are stable across partial fills.
- The main feed's `quantity` is always 1, so gear sells whole.
- Snapshots were published at 15:17–15:18 UTC and again at 16:18 UTC: hourly, about :18 past the hour.

## Items (static namespace)
- `GET /data/wow/item/{id}?namespace=static-forever-eu&locale=en_GB` returns the retail item shape: `name`, `quality.type`, `level`,
  `required_level`, `item_class{id,name}`, `item_subclass{id,name}`, `inventory_type.type`, `purchase_price`,
  `sell_price` (copper), `is_stackable`, `max_count`. Black Lotus: level 60, sell 1000c.
- Many classic-era items 404 here. The collector falls back to `static-classic1x-eu`, then `static-classic-eu`, and records
  `items.source_ns`. **Vendor prices from a fallback namespace are unverified** for Forever; `vendor-flips` labels them.
- `GET /data/wow/search/item?orderby=id&_pageSize=N` works but `resultCountCapped: true`. It isn't needed: about 8k items
  load one by one in a few minutes on the first run, then only new items each hour.

## Quirks handled by the client
- A 404 triggers one retry with the trailing slash toggled; the working form is remembered.
- 429/5xx and transport errors: exponential backoff with jitter, honouring `Retry-After`. 401: token refresh, then retry.
- Unknown auction or item keys are preserved as JSON (`extra`, `item_extra`), so additions to the API aren't lost.
