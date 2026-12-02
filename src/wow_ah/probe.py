"""API probe: discover and verify the WoW: Forever endpoints, save fixtures, write a report.

Run with `ah probe`. Writes:
  fixtures/probe/*.json       small samples (snapshots truncated to the first N auctions)
  data/probe/*.json.gz        full raw responses (gitignored, can be large)
  docs/probe_report.md        machine-generated findings (API_NOTES.md is the curated version)
"""

from __future__ import annotations

import collections
import gzip
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .api import ApiError, BnetClient, make_client
from .config import load_config

SAMPLE_AUCTIONS = 150


class Probe:
    def __init__(self, client: BnetClient, cfg):
        self.c = client
        self.cfg = cfg
        self.dyn = cfg.api["namespace_dynamic"]
        self.static = cfg.api["namespace_static"]
        self.locale = cfg.api.get("locale", "en_GB")
        self.fix_dir = cfg.root / "fixtures" / "probe"
        self.raw_dir = cfg.data_dir / "probe"
        self.fix_dir.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.lines: list[str] = []
        self.report: dict = {"started": datetime.now(timezone.utc).isoformat(), "requests": []}

    # -- helpers ----------------------------------------------------------
    def say(self, s: str = "") -> None:
        print(s, flush=True)
        self.lines.append(s)

    def req(self, path, namespace, *, locale=True, params=None, ims=None, toggle=True, label=None):
        try:
            r = self.c.get(
                path, namespace, params=params, if_modified_since=ims,
                locale=self.locale if locale else None, toggle_slash_on_404=toggle,
            )
        except ApiError as e:
            self.say(f"  ! {path} [{namespace}] -> ERROR {e}")
            self.report["requests"].append({"path": path, "ns": namespace, "error": str(e)})
            return None
        rec = {
            "label": label,
            "path": path,
            "path_used": r.path_used,
            "ns": namespace,
            "status": r.status,
            "bytes": len(r.content),
            "elapsed_s": round(r.elapsed, 2),
            "headers": {k: v for k, v in r.headers.items() if k in (
                "last-modified", "content-type", "content-encoding", "content-length", "etag",
                "cache-control", "date", "x-frame-options", "battlenet-namespace",
                "x-ratelimit-limit", "x-ratelimit-remaining", "retry-after")},
        }
        self.report["requests"].append(rec)
        slash = "" if r.path_used == path or r.status == 404 else f" (worked as {r.path_used})"
        self.say(f"  {r.status} {path} [{namespace}] {len(r.content):,} B in {r.elapsed:.1f}s{slash}")
        return r

    def save(self, name: str, obj, full_bytes: bytes | None = None) -> None:
        (self.fix_dir / f"{name}.json").write_text(json.dumps(obj, indent=1, ensure_ascii=False))
        if full_bytes is not None:
            with gzip.open(self.raw_dir / f"{name}.json.gz", "wb") as f:
                f.write(full_bytes)

    @staticmethod
    def shape(obj, depth=0, max_depth=4):
        """Compact type sketch of a JSON value."""
        if depth > max_depth:
            return "..."
        if isinstance(obj, dict):
            return {k: Probe.shape(v, depth + 1, max_depth) for k, v in obj.items()}
        if isinstance(obj, list):
            return [Probe.shape(obj[0], depth + 1, max_depth)] if obj else []
        return type(obj).__name__

    # -- steps ------------------------------------------------------------
    def run(self) -> dict:
        self.say("# Probe run " + self.report["started"])
        t = self.c.token()
        self.say(f"token ok ({len(t)} chars)")

        self.say("\n## Ruleset index")
        idx = None
        for ns in (self.dyn, self.static):
            r = self.req("/data/wow/ruleset/index", ns, label="ruleset_index")
            if r is not None and r.status == 200:
                idx = r.json()
                self.report["ruleset_index_namespace"] = ns
                self.save(f"ruleset_index__{ns}", idx)
        if idx is None:
            self.say("ruleset index not found in either namespace; trying realm/connected-realm indexes")
            for p in ("/data/wow/realm/index", "/data/wow/connected-realm/index"):
                r = self.req(p, self.dyn)
                if r is not None and r.status == 200:
                    self.save(p.strip("/").replace("/", "_"), r.json())
            self.finish()
            return self.report

        rulesets = self._extract_list(idx, ("rulesets", "ruleset", "results"))
        self.report["ruleset_index_shape"] = self.shape(idx)
        self.say(f"rulesets: {json.dumps(rulesets, ensure_ascii=False)[:2000]}")
        ruleset_ids = [x.get("id") for x in rulesets if isinstance(x, dict) and x.get("id") is not None]
        self.report["ruleset_ids"] = ruleset_ids

        # Also check non-index realm endpoints, to learn whether realms exist at all.
        self.say("\n## Realm endpoints (expect none)")
        for p in ("/data/wow/realm/index", "/data/wow/connected-realm/index"):
            r = self.req(p, self.dyn, label="realm_check")
            if r is not None and r.status == 200:
                self.save("realm_check_" + p.strip("/").replace("/", "_"), r.json())

        self.report["rulesets"] = {}
        for rid in ruleset_ids:
            self.say(f"\n## Ruleset {rid}")
            rinfo = {}
            r = self.req(f"/data/wow/ruleset/{rid}", self.report["ruleset_index_namespace"], label="ruleset")
            if r is not None and r.status == 200:
                rinfo["detail"] = r.json()
                self.save(f"ruleset_{rid}", rinfo["detail"])
            # trailing slash behaviour, explicitly, without toggling
            slash = {}
            for p in (f"/data/wow/ruleset/{rid}/auctions/", f"/data/wow/ruleset/{rid}/auctions"):
                rr = self.req(p, self.dyn, toggle=False, label="auction_index_slash_test")
                slash[p] = rr.status if rr is not None else "error"
            rinfo["auction_index_slash_test"] = slash
            r = self.req(f"/data/wow/ruleset/{rid}/auctions/", self.dyn, label="auction_index")
            if r is None or r.status != 200:
                self.report["rulesets"][rid] = rinfo
                continue
            aidx = r.json()
            self.save(f"auction_index_{rid}", aidx)
            rinfo["auction_index_shape"] = self.shape(aidx)
            houses = self._extract_list(aidx, ("auctions", "auction_houses", "houses", "results"))
            self.say(f"houses: {json.dumps(houses, ensure_ascii=False)[:1500]}")
            rinfo["houses"] = houses
            rinfo["snapshots"] = {}
            for h in houses:
                hid = h.get("id")
                if hid is None:
                    continue
                rinfo["snapshots"][hid] = self.probe_house(rid, hid)
            self.report["rulesets"][rid] = rinfo

        self.say("\n## Retail-style commodities endpoint")
        r = self.req("/data/wow/auctions/commodities", self.dyn, label="retail_commodities")

        self.probe_static()
        self.finish()
        return self.report

    def probe_house(self, rid, hid) -> dict:
        out: dict = {}
        base = f"/data/wow/ruleset/{rid}/auctions/{hid}"
        r = self.req(base, self.dyn, label="snapshot")
        if r is None or r.status != 200:
            out["status"] = r.status if r else "error"
            return out
        body = r.json()
        out["last_modified"] = r.last_modified
        out["bytes"] = len(r.content)
        out["sha256"] = hashlib.sha256(r.content).hexdigest()
        out["top_keys"] = list(body.keys()) if isinstance(body, dict) else type(body).__name__
        auctions = body.get("auctions", []) if isinstance(body, dict) else []
        out.update(self.analyse_auctions(auctions))
        sample = dict(body)
        sample["auctions"] = auctions[:SAMPLE_AUCTIONS]
        sample["_probe_note"] = f"truncated to {SAMPLE_AUCTIONS} of {len(auctions)} auctions"
        self.save(f"snapshot_{rid}_{hid}", sample, full_bytes=r.content)

        # conditional request: does If-Modified-Since give a 304?
        if r.last_modified:
            r2 = self.req(base, self.dyn, ims=r.last_modified, label="snapshot_ims")
            out["if_modified_since_status"] = r2.status if r2 else "error"
            if r2 is not None and r2.status == 200:
                out["ims_same_hash"] = hashlib.sha256(r2.content).hexdigest() == out["sha256"]

        # separate commodities endpoint?
        rc = self.req(base + "/commodities", self.dyn, label="house_commodities")
        out["commodities_status"] = rc.status if rc else "error"
        if rc is not None and rc.status == 200:
            cb = rc.json()
            ca = cb.get("auctions", []) if isinstance(cb, dict) else []
            out["commodities"] = {"bytes": len(rc.content), "top_keys": list(cb.keys()) if isinstance(cb, dict) else None,
                                  "last_modified": rc.last_modified, **self.analyse_auctions(ca)}
            ids_main = {a.get("item", {}).get("id") for a in auctions}
            ids_comm = {a.get("item", {}).get("id") for a in ca}
            out["commodities"]["item_overlap_with_main"] = len(ids_main & ids_comm)
            out["commodities"]["items_only_in_commodities"] = len(ids_comm - ids_main)
            s = dict(cb)
            s["auctions"] = ca[:SAMPLE_AUCTIONS]
            s["_probe_note"] = f"truncated to {SAMPLE_AUCTIONS} of {len(ca)} auctions"
            self.save(f"commodities_{rid}_{hid}", s, full_bytes=rc.content)
        return out

    def analyse_auctions(self, auctions: list) -> dict:
        n = len(auctions)
        keys = collections.Counter()
        item_keys = collections.Counter()
        time_left = collections.Counter()
        no_buyout = 0
        qty_gt1 = 0
        ids = set()
        items = set()
        for a in auctions:
            keys.update(a.keys())
            it = a.get("item", {})
            if isinstance(it, dict):
                item_keys.update(it.keys())
                items.add(it.get("id"))
            time_left[a.get("time_left")] += 1
            if not a.get("buyout") and not a.get("unit_price"):
                no_buyout += 1
            if (a.get("quantity") or 1) > 1:
                qty_gt1 += 1
            ids.add(a.get("id"))
        return {
            "n_auctions": n,
            "distinct_auction_ids": len(ids),
            "distinct_items": len(items),
            "auction_keys": dict(keys),
            "item_keys": dict(item_keys),
            "time_left": dict(time_left),
            "no_buyout": no_buyout,
            "quantity_gt1": qty_gt1,
            "example": auctions[0] if auctions else None,
        }

    def probe_static(self) -> None:
        self.say("\n## Static namespace")
        st: dict = {}
        # Pick sample item ids from saved snapshot fixtures.
        item_ids: list[int] = []
        for f in sorted(self.fix_dir.glob("snapshot_*.json")):
            for a in json.loads(f.read_text()).get("auctions", [])[:40]:
                iid = a.get("item", {}).get("id")
                if iid and iid not in item_ids:
                    item_ids.append(iid)
        for iid in [13468, 2589] + item_ids[:6]:  # Black Lotus, Linen Cloth + samples
            r = self.req(f"/data/wow/item/{iid}", self.static, label="item")
            if r is not None and r.status == 200:
                self.save(f"item_{iid}", r.json())
                st.setdefault("item_example_keys", list(r.json().keys()))
        r = self.req(f"/data/wow/item/{13468}", self.static, locale=False, label="item_all_locales")
        if r is not None and r.status == 200:
            self.save("item_13468_all_locales", r.json())
        r = self.req("/data/wow/item-class/index", self.static, label="item_class_index")
        if r is not None and r.status == 200:
            self.save("item_class_index", r.json())
        # Search endpoint lets us bulk-load item metadata (1000/page) instead of one request per item.
        r = self.req("/data/wow/search/item", self.static, locale=False,
                     params={"orderby": "id", "_pageSize": 5, "id": "[1,]"}, label="item_search")
        if r is not None and r.status == 200:
            body = r.json()
            st["search_top_keys"] = list(body.keys())
            st["search_page_info"] = {k: body.get(k) for k in ("page", "pageSize", "maxPageSize", "pageCount")}
            self.save("item_search_sample", body)
        r = self.req("/data/wow/media/item/13468", self.static, label="item_media")
        self.report["static"] = st

    @staticmethod
    def _extract_list(obj, keys) -> list:
        if isinstance(obj, list):
            return obj
        for k in keys:
            v = obj.get(k)
            if isinstance(v, list):
                return v
        for v in obj.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v
        return []

    def finish(self) -> None:
        self.report["finished"] = datetime.now(timezone.utc).isoformat()
        docs = self.cfg.root / "docs"
        docs.mkdir(exist_ok=True)
        (docs / "probe_report.json").write_text(json.dumps(self.report, indent=1, default=str, ensure_ascii=False))
        (docs / "probe_report.md").write_text("\n".join(self.lines) + "\n")
        self.say(f"\nwrote {docs / 'probe_report.json'} and fixtures in {self.fix_dir}")


def main() -> None:
    cfg = load_config()
    c = make_client(cfg)
    t0 = time.time()
    try:
        Probe(c, cfg).run()
    finally:
        c.close()
    print(f"probe done in {time.time() - t0:.0f}s")
