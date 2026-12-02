"""Synthetic market + fake Battle.net client for end-to-end tests without network access.

Mirrors what the probe observed (docs/API_NOTES.md): global house ids listed identically under every ruleset,
an index with ruleset ids only, separate `auctions` (buyout, non-stackables) and `commodities` (unit_price,
stackables) feeds, an empty house, and items that 404 in static-forever-eu but exist in a classic namespace.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from wow_ah.api import ApiResponse

BUCKETS = [("SHORT", 0.5), ("MEDIUM", 2), ("LONG", 12), ("VERY_LONG", 48)]

# id: (name, quality, class, subclass, vendor sell price, base AH price, stackable)
ITEMS = {
    13468: ("Black Lotus", "UNCOMMON", 7, 9, 1000, 2_000_000, True),
    2589: ("Linen Cloth", "COMMON", 7, 5, 13, 1_000, True),
    12359: ("Thorium Bar", "COMMON", 7, 7, 600, 15_000, True),
    14047: ("Runecloth", "COMMON", 7, 5, 400, 8_000, True),
    7909: ("Aquamarine", "UNCOMMON", 7, 4, 1000, 20_000, True),
    4338: ("Mageweave Cloth", "COMMON", 7, 5, 250, 230, True),  # AH price under vendor -> vendor flips
    19019: ("Thunderfury", "LEGENDARY", 2, 7, 0, 500_000_000, False),  # rare, unique: noise
    1483: ("Face Smasher", "UNCOMMON", 2, 4, 2025, 60_000, False),     # only in static-classic1x-eu
}
CLASSIC_ONLY = {1483}

HOUSES = {  # house_id: (name, price multiplier); 112 exists but is always empty
    110: ("Alliance Auction House", 1.0),
    113: ("Horde Auction House", 1.3),
    116: ("Blackwater Auction House", 1.1),
}
EMPTY_HOUSE = 112


def bucket_for(hours_left: float) -> str:
    for name, limit in BUCKETS:
        if hours_left <= limit:
            return name
    return "VERY_LONG"


class Market:
    """Hourly evolving set of auctions per house. Records ground-truth sales."""

    def __init__(self, seed: int = 1, start: datetime | None = None):
        self.rng = random.Random(seed)
        self.t = start or datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc)
        self.next_id = 381_000_000
        self.auctions: dict[int, dict[int, dict]] = {h: {} for h in HOUSES}
        self.truth_sold: dict[int, list] = {h: [] for h in HOUSES}
        self.truth_cancelled: dict[int, int] = {h: 0 for h in HOUSES}
        for h in HOUSES:
            for _ in range(80):
                self._post(h, hours_back=self.rng.uniform(0, 40))

    def price(self, item: int, house: int) -> float:
        base = ITEMS[item][5] * HOUSES[house][1]
        hour = self.t.hour
        season = 1.0 + 0.15 * (1 if 18 <= hour <= 22 else -0.3 if 3 <= hour <= 7 else 0)
        return base * season

    def _post(self, house: int, hours_back: float = 0.0) -> None:
        item = self.rng.choice(list(ITEMS))
        if item == 19019 and self.rng.random() > 0.05:
            item = 2589
        stack = ITEMS[item][6]
        qty = self.rng.choice([1, 5, 10, 20]) if stack else 1
        unit = self.price(item, house) * self.rng.uniform(0.85, 1.3)
        if self.rng.random() < 0.03:
            unit *= 0.5  # a deal
        duration = self.rng.choice([12, 24, 48])
        self.auctions[house][self.next_id] = {
            "item": item, "qty": qty, "unit": int(unit), "expires": self.t.timestamp() + (duration - hours_back) * 3600,
            "bid_only": (not stack) and self.rng.random() < 0.05,
        }
        self.next_id += 1

    def step(self, hours: float = 1.0) -> None:
        self.t = self.t + timedelta(hours=hours)
        now = self.t.timestamp()
        for h, aucs in self.auctions.items():
            for aid in list(aucs):
                a = aucs[aid]
                if a["expires"] <= now:
                    del aucs[aid]
                    continue
                if ITEMS[a["item"]][6]:
                    if self.rng.random() < 0.03 * hours:  # commodity seller cancels
                        self.truth_cancelled[h] += 1
                        del aucs[aid]
                    continue
                cheap = a["unit"] <= self.price(a["item"], h)
                p = (0.25 if cheap else 0.04) * hours
                if not a["bid_only"] and self.rng.random() < p:
                    self.truth_sold[h].append((aid, a["item"], a["qty"], a["unit"]))
                    del aucs[aid]
            # commodity buyers: the house fills each purchase from the cheapest listing up (partial fills allowed)
            for item, spec in ITEMS.items():
                if not spec[6] or item == 4338:  # no AH demand for Mageweave: it stays under vendor price
                    continue
                want = int(self.rng.expovariate(1 / 12) * hours)
                book = sorted((a["unit"], aid) for aid, a in aucs.items() if a["item"] == item)
                for unit, aid in book:
                    if want <= 0 or unit > self.price(item, h) * 1.15:
                        break
                    a = aucs[aid]
                    take = min(want, a["qty"])
                    want -= take
                    self.truth_sold[h].append((aid, item, take, unit))
                    a["qty"] -= take
                    if a["qty"] == 0:
                        del aucs[aid]
            for _ in range(int(self.rng.uniform(5, 10) * hours)):
                self._post(h)

    def body(self, house: int, kind: str = "auctions") -> dict:
        now = self.t.timestamp()
        out = []
        for aid, a in self.auctions.get(house, {}).items():
            stack = ITEMS[a["item"]][6]
            if (kind == "commodities") != stack:
                continue
            d = {"id": aid, "item": {"id": a["item"]}, "quantity": a["qty"],
                 "time_left": bucket_for((a["expires"] - now) / 3600)}
            if kind == "commodities":
                d["unit_price"] = a["unit"]
            else:
                d["item"].update({"context": 1, "modifiers": [{"type": 28, "value": 5249}]})
                if not a["bid_only"]:
                    d["buyout"] = a["unit"] * a["qty"]
                else:
                    d["bid"] = int(a["unit"] * 0.8)
            out.append(d)
        base = f"https://eu.api.blizzard.com/data/wow/ruleset/1/auctions/{house}"
        if kind == "commodities":
            return {"_links": {"self": {"href": base + "/commodities"}}, "auctions": out}
        name = HOUSES.get(house, ("Alliance Auction House",))[0]
        body = {"_links": {"self": {"href": base}}, "id": house, "name": name,
                "commodities": {"href": base + "/commodities"}, "ruleset": {"href": "..."}}
        if out:
            body["auctions"] = out
        return body


def item_json(iid: int) -> dict:
    name, quality, cls, sub, sell, _, stack = ITEMS[iid]
    return {
        "id": iid, "name": name, "quality": {"type": quality, "name": quality.title()}, "level": 60,
        "required_level": 0, "item_class": {"id": cls, "name": "Trade Goods"}, "item_subclass": {"id": sub, "name": "Misc"},
        "inventory_type": {"type": "NON_EQUIP", "name": "Non-equippable"}, "purchase_price": sell * 4,
        "sell_price": sell, "is_stackable": stack, "max_count": 0,
    }


class FakeClient:
    """Mimics BnetClient.get() against a Market."""

    RULESETS = {1: "PvP", 2: "Normal", 3: "Roleplay", 15: "Roleplay PvP"}

    def __init__(self, market: Market):
        self.m = market
        self.calls: list[str] = []

    def _resp(self, path, body, status=200, lm=None):
        headers = {"content-type": "application/json"}
        if lm:
            headers["last-modified"] = lm
        content = b"" if status in (304, 404) else json.dumps(body).encode()
        return ApiResponse(status, "https://fake" + path, headers, content, path, 0.01)

    def get(self, path, namespace, params=None, if_modified_since=None, locale=None, toggle_slash_on_404=True):
        self.calls.append(path)
        lm = format_datetime(self.m.t, usegmt=True)
        parts = path.strip("/").split("/")  # data wow ruleset 1 auctions 110 [commodities]
        if path == "/data/wow/ruleset/index":
            return self._resp(path, {"rulesets": [{"key": {"href": "..."}, "id": r} for r in self.RULESETS]})
        if parts[:3] == ["data", "wow", "ruleset"] and len(parts) == 4:
            return self._resp(path, {"id": int(parts[3]), "name": self.RULESETS[int(parts[3])]})
        if parts[:3] == ["data", "wow", "ruleset"] and len(parts) == 5 and parts[4] == "auctions":
            houses = sorted([*HOUSES, EMPTY_HOUSE])
            names = {**{h: n for h, (n, _) in HOUSES.items()}, EMPTY_HOUSE: "Alliance Auction House"}
            return self._resp(path, {"auctions": [{"key": {"href": "..."}, "name": names[h], "id": h} for h in houses]})
        if parts[:3] == ["data", "wow", "ruleset"] and len(parts) in (6, 7) and parts[4] == "auctions":
            hid = int(parts[5])
            kind = parts[6] if len(parts) == 7 else "auctions"
            if if_modified_since == lm:
                return self._resp(path, None, status=304, lm=lm)
            return self._resp(path, self.m.body(hid, kind), lm=lm)
        if path.startswith("/data/wow/item/"):
            iid = int(path.rsplit("/", 1)[1])
            in_forever = iid in ITEMS and iid not in CLASSIC_ONLY
            if (namespace == "static-forever-eu" and in_forever) or (namespace != "static-forever-eu" and iid in ITEMS):
                return self._resp(path, item_json(iid))
            return self._resp(path, None, status=404)
        return self._resp(path, None, status=404)

    def close(self):
        pass
