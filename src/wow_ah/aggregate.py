"""Per-item aggregates for one snapshot.

Prices are per unit, in copper. p10 and median are *quantity-weighted*: they are the
unit price at which 10% / 50% of the units on sale could be bought, which is what a
buyer actually faces for stackables (one 200-stack is not one data point).
Bid-only auctions count towards n_auctions and total_qty but not price stats.
"""

from __future__ import annotations

from collections import defaultdict

import pyarrow as pa


def weighted_quantile(prices_qty: list[tuple[float, int]], q: float) -> float | None:
    """Smallest price p such that units priced <= p are >= q of all units."""
    if not prices_qty:
        return None
    pts = sorted(prices_qty)
    total = sum(n for _, n in pts)
    target = q * total
    cum = 0
    for p, n in pts:
        cum += n
        if cum >= target:
            return p
    return pts[-1][0]


def aggregate(table: pa.Table) -> list[dict]:
    d = table.to_pydict()
    by_item: dict[int, dict] = defaultdict(lambda: {"n": 0, "qty": 0, "pq": []})
    for item_id, qty, unit in zip(d["item_id"], d["quantity"], d["unit_price"]):
        s = by_item[item_id]
        s["n"] += 1
        s["qty"] += qty
        if unit is not None and unit > 0:
            s["pq"].append((unit, qty))
    out = []
    for item_id, s in by_item.items():
        pq = s["pq"]
        out.append(
            {
                "item_id": item_id,
                "n_auctions": s["n"],
                "n_buyout_auctions": len(pq),
                "total_qty": s["qty"],
                "buyout_qty": sum(n for _, n in pq),
                "min_buyout": min(p for p, _ in pq) if pq else None,
                "p10": weighted_quantile(pq, 0.10),
                "median": weighted_quantile(pq, 0.50),
            }
        )
    return out
