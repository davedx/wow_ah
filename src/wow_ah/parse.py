"""Normalise auction JSON into flat rows / Arrow tables.

Tolerant of shape differences: total `buyout` (classic style) or per-unit
`unit_price` (retail commodities style), missing quantity (=1), missing bid.
Unknown keys are preserved as JSON in `extra` so nothing is silently lost.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

import pyarrow as pa

KNOWN_TOP = {"id", "item", "bid", "buyout", "unit_price", "quantity", "time_left"}
KNOWN_ITEM = {"id", "rand", "seed"}

AUCTION_SCHEMA = pa.schema(
    [
        ("auction_id", pa.int64()),
        ("item_id", pa.int64()),
        ("quantity", pa.int64()),
        ("bid", pa.int64()),          # total for the stack, copper; null if none
        ("buyout", pa.int64()),       # total for the stack, copper; null if bid-only
        ("unit_price", pa.float64()), # buyout / quantity, copper; null if bid-only
        ("time_left", pa.string()),
        ("item_rand", pa.int64()),
        ("item_seed", pa.int64()),
        ("item_extra", pa.string()),  # JSON of any other item keys (modifiers, bonus lists, ...)
        ("extra", pa.string()),       # JSON of any other auction keys
    ]
)


def _int(v: Any) -> int | None:
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def normalise_auction(a: dict) -> dict | None:
    item = a.get("item")
    if isinstance(item, dict):
        item_id = _int(item.get("id"))
    else:
        item_id = _int(item)
        item = {}
    auction_id = _int(a.get("id"))
    if item_id is None or auction_id is None:
        return None
    qty = _int(a.get("quantity")) or 1
    bid = _int(a.get("bid")) or None
    buyout = _int(a.get("buyout")) or None
    unit = None
    if a.get("unit_price") is not None and _int(a.get("unit_price")):
        unit = float(a["unit_price"])
        if buyout is None:
            buyout = int(round(unit * qty))
    elif buyout:
        unit = buyout / qty
    item_extra = {k: v for k, v in item.items() if k not in KNOWN_ITEM}
    extra = {k: v for k, v in a.items() if k not in KNOWN_TOP}
    return {
        "auction_id": auction_id,
        "item_id": item_id,
        "quantity": qty,
        "bid": bid,
        "buyout": buyout,
        "unit_price": unit,
        "time_left": a.get("time_left"),
        "item_rand": _int(item.get("rand")),
        "item_seed": _int(item.get("seed")),
        "item_extra": json.dumps(item_extra, separators=(",", ":")) if item_extra else None,
        "extra": json.dumps(extra, separators=(",", ":")) if extra else None,
    }


def extract_auctions(body: Any) -> list[dict]:
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        v = body.get("auctions")
        if isinstance(v, list):
            return v
    return []


def auctions_to_table(raw_auctions: Iterable[dict]) -> pa.Table:
    rows = [r for r in (normalise_auction(a) for a in raw_auctions) if r is not None]
    cols = {name: [r[name] for r in rows] for name in AUCTION_SCHEMA.names}
    return pa.table(cols, schema=AUCTION_SCHEMA)
