"""Synthetic market + fake Battle.net client for end-to-end tests without network access."""

from __future__ import annotations

import json
import random
from email.utils import format_datetime
from datetime import datetime, timezone

from wow_ah.api import ApiResponse

BUCKETS = [("SHORT", 0.5), ("MEDIUM", 2), ("LONG", 12), ("VERY_LONG", 48)]

ITEMS = {
    13468: ("Black Lotus", "UNCOMMON", 7, 9, 1000, 2_000_000),     # price ~200g
    2589: ("Linen Cloth", "COMMON", 7, 5, 13, 1_000),
    12359: ("Thorium Bar", "COMMON", 7, 7, 600, 15_000),
    14047: ("Runecloth", "COMMON", 7, 5, 400, 8_000),
    19019: ("Thunderfury", "LEGENDARY", 2, 7, 0, 50_000_000_0),
    7909: ("Aquamarine", "UNCOMMON", 7, 4, 1000, 20_000),
    4338: ("Mageweave Cloth", "COMMON", 7, 5, 250, 300),  # AH price far below vendor -> vendor flip
}

HOUSES = {2: ("Alliance Auction House", 1.0), 6: ("Horde Auction House", 1.3), 7: ("Blackwater Auction House", 1.1)}


def bucket_for(hours_left: float) -> str:
    for name, limit in BUCKETS:
        if hours_left <= limit:
            return name
    return "VERY_LONG"


class Market:
    """Hourly evolving set of auctions per house. Records ground truth sales/expiries."""

    def __init__(self, seed: int = 1, start: datetime | None = None, ruleset_id: int = 1):
        self.rng = random.Random(seed)
        self.t = start or datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc)
        self.ruleset_id = ruleset_id
        self.next_id = 1_000_000
        # house -> {auction_id: dict(item, qty, unit, expires_at)}
        self.auctions: dict[int, dict[int, dict]] = {h: {} for h in HOUSES}
        self.truth_sold: dict[int, list] = {h: [] for h in HOUSES}
        for h in HOUSES:
            for _ in range(60):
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
        stack = ITEMS[item][4] > 0 and item not in (19019,)
        qty = self.rng.choice([1, 5, 10, 20]) if stack else 1
        unit = self.price(item, house) * self.rng.uniform(0.85, 1.3)
        if self.rng.random() < 0.03:
            unit *= 0.5  # a deal
        duration = self.rng.choice([12, 24, 48])
        self.auctions[house][self.next_id] = {
            "item": item, "qty": qty, "unit": int(unit), "expires": self.t.timestamp() + (duration - hours_back) * 3600,
            "bid_only": self.rng.random() < 0.05,
        }
        self.next_id += 1

    def step(self, hours: float = 1.0) -> None:
        from datetime import timedelta
        self.t = self.t + timedelta(hours=hours)
        now = self.t.timestamp()
        for h, aucs in self.auctions.items():
            for aid in list(aucs):
                a = aucs[aid]
                if a["expires"] <= now:
                    del aucs[aid]
                    continue
                cheap = a["unit"] <= self.price(a["item"], h) * 1.0
                p = (0.25 if cheap else 0.04) * hours
                if not a["bid_only"] and self.rng.random() < p:
                    self.truth_sold[h].append((aid, a["item"], a["qty"], a["unit"]))
                    del aucs[aid]
            for _ in range(int(self.rng.uniform(4, 9) * hours)):
                self._post(h)

    def body(self, house: int) -> dict:
        now = self.t.timestamp()
        out = []
        for aid, a in self.auctions[house].items():
            d = {
                "id": aid,
                "item": {"id": a["item"]},
                "bid": int(a["unit"] * a["qty"] * 0.8),
                "quantity": a["qty"],
                "time_left": bucket_for((a["expires"] - now) / 3600),
            }
            if not a["bid_only"]:
                d["buyout"] = a["unit"] * a["qty"]
            if a["item"] == 19019:
                d["item"]["rand"] = 0
                d["item"]["seed"] = 12345
            out.append(d)
        return {
            "_links": {"self": {"href": "https://eu.api.blizzard.com/data/wow/ruleset/1/auctions/2?namespace=x"}},
            "id": house,
            "name": HOUSES[house][0],
            "auctions": out,
        }


def item_json(iid: int) -> dict:
    name, quality, cls, sub, sell, _ = ITEMS[iid]
    return {
        "id": iid, "name": name, "quality": {"type": quality, "name": quality.title()}, "level": 60,
        "required_level": 0, "item_class": {"id": cls, "name": "Trade Goods"}, "item_subclass": {"id": sub, "name": "Misc"},
        "inventory_type": {"type": "NON_EQUIP", "name": "Non-equippable"}, "purchase_price": sell * 4,
        "sell_price": sell, "is_stackable": sell > 0, "max_count": 0,
    }


class FakeClient:
    """Mimics BnetClient.get() against a Market."""

    def __init__(self, market: Market):
        self.m = market
        self.calls: list[str] = []

    def _resp(self, path, body, status=200, lm=None):
        headers = {"content-type": "application/json"}
        if lm:
            headers["last-modified"] = lm
        content = b"" if status == 304 else json.dumps(body).encode()
        return ApiResponse(status, "https://fake" + path, headers, content, path, 0.01)

    def get(self, path, namespace, params=None, if_modified_since=None, locale=None, toggle_slash_on_404=True):
        self.calls.append(path)
        lm = format_datetime(self.m.t, usegmt=True)
        rid = self.m.ruleset_id
        if path == "/data/wow/ruleset/index":
            return self._resp(path, {"rulesets": [{"id": rid, "name": "PvP"}]})
        if path.rstrip("/") == f"/data/wow/ruleset/{rid}/auctions":
            return self._resp(path, {"auctions": [{"id": h, "name": n} for h, (n, _) in HOUSES.items()]})
        if path.startswith(f"/data/wow/ruleset/{rid}/auctions/"):
            hid = int(path.rsplit("/", 1)[1])
            if if_modified_since == lm:
                return self._resp(path, None, status=304, lm=lm)
            return self._resp(path, self.m.body(hid), lm=lm)
        if path.startswith("/data/wow/item/"):
            iid = int(path.rsplit("/", 1)[1])
            if iid in ITEMS:
                return self._resp(path, item_json(iid))
            return self._resp(path, {"code": 404}, status=404)
        return self._resp(path, {"code": 404}, status=404)

    def close(self):
        pass
