"""Estimated sales by diffing consecutive snapshots of the same house.

Method (see docs/DECISIONS.md, "Estimated sales"):
  * An auction present in the previous snapshot and absent from the current one
    "disappeared". If its last-seen time-left bucket guarantees it had more time
    remaining than elapsed between the two snapshots, it cannot have expired, so it
    was bought out (or cancelled — indistinguishable). Counted as a sale at its
    buyout price.
  * If the bucket allows that it might have expired (e.g. SHORT), it is counted as
    *ambiguous* and excluded from sales.
  * Bid-only auctions (no buyout) are excluded: they only end at expiry.
  * An auction whose quantity dropped (partial purchase of a commodity listing) counts the
    difference as sold. These are certain buys: a listing can't be partially cancelled.
  * Commodities (cheapest-first rule): the commodity house fills buys from the cheapest
    listing up. On real data 1305 of 1306 partially bought listings were exactly the
    cheapest survivor. So a commodity listing that vanished while a *cheaper* listing of
    the same item survived the whole window cannot have been bought. It is counted as
    *cancelled* (units_cancelled), not sold. That's about 11-13% of long-bucket commodity
    disappearances.
  * Repost suspects (both feeds): a "sold" listing whose exact variant (item_id + item_extra +
    quantity) shows up as a *new* listing at the *same or lower* unit price in the same window
    looks like a cancel-and-repost. Such units stay in units_sold (upper bound) and are also
    counted in units_repost_suspect, so units_sold - units_repost_suspect is a lower bound.
    Same-price relists were added on 2026-12-05: a Blackwater Sewing Machine seller who
    cancelled and reposted 12-13 units at 6.80g every hour had looked like ~110 sales a day.
Limits: commodity cancellations at or below the cheapest survivor, and gear cancellations
without a cheaper repost, still look like sales; another seller posting the same gear
variant cheaper makes a real sale look like a suspect; listings posted and bought within
one window are never seen; long gaps make more auctions ambiguous; bid wins are missed.
"""

from __future__ import annotations

from collections import defaultdict

import pyarrow as pa

# Minimum remaining minutes guaranteed by each time-left bucket. Conservative defaults;
# overridable in config.toml [sales].bucket_min_minutes.
DEFAULT_BUCKET_MIN_MINUTES = {"SHORT": 0, "MEDIUM": 30, "LONG": 120, "VERY_LONG": 480}


def _index(table: pa.Table) -> dict[int, tuple]:
    cols = ["auction_id", "item_id", "quantity", "buyout", "unit_price", "time_left", "item_extra"]
    d = table.select(cols).to_pydict()
    return {
        aid: (iid, q, b, u, tl, ex)
        for aid, iid, q, b, u, tl, ex in zip(*(d[c] for c in cols))
    }


def detect_sales(
    prev: pa.Table,
    cur: pa.Table,
    elapsed_seconds: float,
    bucket_min_minutes: dict[str, int] | None = None,
    kind: str = "auctions",
) -> tuple[list[dict], dict]:
    """Returns (per-item sales rows, window summary). kind='commodities' enables the cheapest-first rule."""
    buckets = bucket_min_minutes or DEFAULT_BUCKET_MIN_MINUTES
    elapsed_min = max(elapsed_seconds, 0) / 60.0
    p = _index(prev)
    c = _index(cur)
    # cheapest listing per item that existed through the whole window (commodity cheapest-first rule)
    min_survivor: dict[int, float] = {}
    if kind == "commodities":
        for aid, (iid, _q, _b, unit, _tl, _ex) in p.items():
            if aid in c and unit is not None and (iid not in min_survivor or unit < min_survivor[iid]):
                min_survivor[iid] = unit
    # cheapest new listing per exact variant, for repost detection
    new_min: dict[tuple, float] = {}
    for aid, (iid, qty, _b, unit, _tl, ex) in c.items():
        if aid not in p and unit:
            k = (iid, ex, qty)
            if k not in new_min or unit < new_min[k]:
                new_min[k] = unit
    per_item: dict[int, dict] = defaultdict(
        lambda: {"units_sold": 0, "gold_copper": 0, "n_auctions_sold": 0, "n_ambiguous": 0, "units_ambiguous": 0,
                 "units_repost_suspect": 0, "units_cancelled": 0}
    )
    summary = {"n_disappeared": 0, "n_sold": 0, "n_ambiguous": 0, "n_no_buyout": 0, "n_partial": 0,
               "n_repost_suspect": 0, "n_cancelled": 0}
    for aid, (iid, qty, buyout, unit, tl, ex) in p.items():
        now = c.get(aid)
        if now is not None:
            new_qty = now[1]
            if new_qty < qty and unit:
                sold = qty - new_qty
                s = per_item[iid]
                s["units_sold"] += sold
                s["gold_copper"] += int(round(unit * sold))
                s["n_auctions_sold"] += 1
                summary["n_partial"] += 1
            continue
        summary["n_disappeared"] += 1
        if not buyout:
            summary["n_no_buyout"] += 1
            continue
        min_left = buckets.get(tl or "", 0)
        s = per_item[iid]
        floor = min_survivor.get(iid)
        if min_left > elapsed_min and floor is not None and unit is not None and unit > floor:
            # couldn't have expired, and a cheaper listing survived: not bought, so cancelled
            s["units_cancelled"] += qty
            summary["n_cancelled"] += 1
        elif min_left > elapsed_min:
            s["units_sold"] += qty
            s["gold_copper"] += int(buyout)
            s["n_auctions_sold"] += 1
            summary["n_sold"] += 1
            # same-or-cheaper relist of the exact variant/stack size: cancel-and-repost suspect
            relist = new_min.get((iid, ex, qty))
            if relist is not None and unit is not None and relist <= unit:
                s["units_repost_suspect"] += qty
                summary["n_repost_suspect"] += 1
        else:
            s["n_ambiguous"] += 1
            s["units_ambiguous"] += qty
            summary["n_ambiguous"] += 1
    rows = [{"item_id": iid, **v} for iid, v in per_item.items()]
    return rows, summary
