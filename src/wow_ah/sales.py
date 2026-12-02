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
  * An auction whose quantity dropped (partial purchase of a commodity listing, if
    the API ever reports that) counts the difference as sold.
Limits: cancellations look like sales; long gaps between snapshots make more
auctions ambiguous, so sales are under-counted after outages; bid wins are missed.
"""

from __future__ import annotations

from collections import defaultdict

import pyarrow as pa

# Minimum remaining minutes guaranteed by each time-left bucket. Conservative defaults;
# overridable in config.toml [sales].bucket_min_minutes.
DEFAULT_BUCKET_MIN_MINUTES = {"SHORT": 0, "MEDIUM": 30, "LONG": 120, "VERY_LONG": 480}


def _index(table: pa.Table) -> dict[int, tuple]:
    d = table.select(["auction_id", "item_id", "quantity", "buyout", "unit_price", "time_left"]).to_pydict()
    return {
        aid: (iid, q, b, u, tl)
        for aid, iid, q, b, u, tl in zip(
            d["auction_id"], d["item_id"], d["quantity"], d["buyout"], d["unit_price"], d["time_left"]
        )
    }


def detect_sales(
    prev: pa.Table,
    cur: pa.Table,
    elapsed_seconds: float,
    bucket_min_minutes: dict[str, int] | None = None,
) -> tuple[list[dict], dict]:
    """Returns (per-item sales rows, window summary)."""
    buckets = bucket_min_minutes or DEFAULT_BUCKET_MIN_MINUTES
    elapsed_min = max(elapsed_seconds, 0) / 60.0
    p = _index(prev)
    c = _index(cur)
    per_item: dict[int, dict] = defaultdict(
        lambda: {"units_sold": 0, "gold_copper": 0, "n_auctions_sold": 0, "n_ambiguous": 0, "units_ambiguous": 0}
    )
    summary = {"n_disappeared": 0, "n_sold": 0, "n_ambiguous": 0, "n_no_buyout": 0, "n_partial": 0}
    for aid, (iid, qty, buyout, unit, tl) in p.items():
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
        if min_left > elapsed_min:
            s["units_sold"] += qty
            s["gold_copper"] += int(buyout)
            s["n_auctions_sold"] += 1
            summary["n_sold"] += 1
        else:
            s["n_ambiguous"] += 1
            s["units_ambiguous"] += qty
            summary["n_ambiguous"] += 1
    rows = [{"item_id": iid, **v} for iid, v in per_item.items()]
    return rows, summary
