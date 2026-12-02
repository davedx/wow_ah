"""`ah` command line. Every analysis command prints a compact table, or JSON with --json."""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import sys
import time
from datetime import datetime

from .config import load_config


# --------------------------------------------------------------------------- output

def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        if abs(v) >= 1000:
            return f"{v:,.0f}"
        if abs(v) >= 10:
            return f"{v:.1f}"
        return f"{v:.4g}" if abs(v) < 1 else f"{v:.2f}"
    s = str(v)
    return s if len(s) <= 32 else s[:31] + "…"


def print_table(rows: list[dict], title: str | None = None) -> None:
    if title:
        print(f"\n{title}")
    if not rows:
        print("  (no rows)")
        return
    cols = list(rows[0].keys())
    cells = [[_fmt(r.get(c)) for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    print("  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    for row in cells:
        print("  ".join(v.rjust(w) if _numeric(v) else v.ljust(w) for v, w in zip(row, widths)))


def _numeric(s: str) -> bool:
    return s.replace(",", "").replace(".", "").replace("-", "").replace("e", "").isdigit()


def emit(args, payload: dict, tables: list[tuple[str, list[dict]]], notes: list[str] | None = None) -> None:
    if args.json:
        print(json.dumps(payload, default=str, indent=1))
        return
    f = payload.get("freshness") or {}
    if f.get("latest_ts"):
        ts = datetime.fromtimestamp(f["latest_ts"]).strftime("%Y-%m-%d %H:%M")
        print(f"data as of {ts} local ({f['age_min']} min ago), {f['history_days']} days of history")
    if f.get("warning"):
        print(f"WARNING: {f['warning']}")
    for title, rows in tables:
        print_table(rows, title)
    for n in notes or []:
        print(f"note: {n}")


def _fees_note(cfg) -> str:
    fe = cfg.fees
    return (f"fees (config.toml; cut/deposit % are from a client check, not official Blizzard notes): faction cut "
            f"{fe['faction_ah_cut']:.0%}, Blackwater cut {fe['neutral_ah_cut']:.0%}, deposit {fe['faction_deposit_rate']:.0%}/"
            f"{fe['neutral_deposit_rate']:.0%} of vendor price for {fe.get('listing_hours', '?')}h listings (refunded on sale). "
            "Prices in gold per unit.")


# --------------------------------------------------------------------------- commands

def setup_logging(cfg, name: str, verbose: bool = False) -> None:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(cfg.log_dir / f"{name}.log", maxBytes=5_000_000, backupCount=5)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    # Under launchd stderr is a file that is never rotated: keep it to warnings; the full log is logs/<name>.log.
    sh.setLevel(logging.INFO if verbose and sys.stderr.isatty() else logging.WARNING)
    sh.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    root.addHandler(sh)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def cmd_probe(cfg, args):
    from .probe import main
    setup_logging(cfg, "probe", verbose=True)
    main()


def cmd_collect(cfg, args):
    from .collect import Collector, run_lock
    setup_logging(cfg, "collector", verbose=True)
    with run_lock(cfg.data_dir):
        res = Collector(cfg).run()
    print(json.dumps(res))
    if res["status"] == "failed":
        sys.exit(1)


def cmd_rebuild_sales(cfg, args):
    from . import db as dbm
    from .collect import rebuild_sales, run_lock
    from .sales import DEFAULT_BUCKET_MIN_MINUTES
    setup_logging(cfg, "collector", verbose=True)
    buckets = {**DEFAULT_BUCKET_MIN_MINUTES, **cfg.raw.get("sales", {}).get("bucket_min_minutes", {})}
    with run_lock(cfg.data_dir):
        n = rebuild_sales(dbm.connect(cfg.db_path), cfg.data_dir, buckets)
    print(f"recomputed {n} sales windows")


def cmd_items(cfg, args):
    from . import db as dbm
    from .api import make_client
    from .items import refresh_items
    setup_logging(cfg, "collector", verbose=True)
    con = dbm.connect(cfg.db_path)
    c = make_client(cfg)
    print(f"fetched {refresh_items(con, c, cfg, limit=args.limit)} items")


def cmd_health(cfg, args):
    from . import db as dbm
    from .health import health
    h = health(dbm.connect(cfg.db_path), window_hours=args.hours)
    if args.json:
        print(json.dumps(h, default=str, indent=1))
        return
    rows = []
    for x in h["houses"]:
        rows.append({
            "grp": x["group_id"], "house": f"{x['house_id']} {x['house'] or ''}", "kind": x["kind"],
            "auctions": x["auctions_now"],
            "last_ok_fetch": _ago(x["last_ok_fetch_min_ago"]), "last_new_snap": _ago(x["last_new_snapshot_min_ago"]),
            f"snaps_{args.hours}h": x[f"snapshots_{args.hours}h"], "snaps_total": x["snapshots_total"],
            "gaps": ("empty house" if x["empty"] else
                     ", ".join(f"{g['hours']}h" + ("(ongoing)" if g["to"] is None else "") for g in x["gaps"]) or "none"),
            "last_error": (f"{_ago(x['last_error']['min_ago'])}: {x['last_error']['error']}" if x["last_error"] else "-"),
        })
    print_table(rows, "Houses")
    print_table([{k: (v if k not in ("started_at", "finished_at") else _ts(v)) for k, v in r.items()}
                 for r in h["recent_runs"]], "Recent runs")
    print(f"\nitems cached: {h['items_cached']} (not in any namespace: {h['items_missing_in_api']}, from classic "
          f"fallback namespaces: {h['items_from_fallback_namespace']}), seen without metadata: {h['items_without_metadata']}")
    for k, v in h["launchd"].items():
        print(f"launchd {k}: {v}")


def _ago(m):
    if m is None:
        return "never"
    return f"{m}m ago" if m < 120 else f"{m / 60:.1f}h ago"


def _ts(t):
    return datetime.fromtimestamp(t).strftime("%m-%d %H:%M") if t else "-"


def cmd_retention(cfg, args):
    from . import db as dbm
    from .retention import apply_retention
    setup_logging(cfg, "retention", verbose=True)
    days = args.days or cfg.retention_days
    print(json.dumps(apply_retention(dbm.connect(cfg.db_path), cfg.data_dir, days, vacuum=args.vacuum)))


def _acon(cfg):
    from . import analysis
    return analysis, analysis.connect(cfg)


def _pick_item(an, con, query):
    found = an.resolve_items(con, query)
    if not found:
        raise SystemExit(f"no item matching {query!r} (item metadata may still be loading; try an item id)")
    return found


def cmd_price(cfg, args):
    an, con = _acon(cfg)
    found = _pick_item(an, con, args.item)
    ids = [i for i, _ in found[: args.max_matches]]
    rows = an.price(con, ids, args.group)
    notes = [_fees_note(cfg), "min/p10/median = current snapshot; med7/med30 = median of hourly p10 over 7/30 days; "
             "n_snap = snapshots behind each median; sold = estimated units (see DECISIONS.md)."]
    if len(found) > 1:
        notes.insert(0, "matched: " + "; ".join(f"{i} {n}" for i, n in found))
    emit(args, {"freshness": an.freshness(con), "matches": found, "rows": rows}, [(None, rows)], notes)


def cmd_seasonality(cfg, args):
    an, con = _acon(cfg)
    found = _pick_item(an, con, args.item)
    iid, name = found[0]
    res = an.seasonality(con, iid, args.group, args.house)
    fr = an.freshness(con)
    notes = ["price_index = avg of (snapshot p10 / item's overall median p10); <1 means cheaper than usual at that time.",
             f"times are {cfg.analysis.get('timezone')}; n_days = distinct days behind each bucket."]
    if (fr.get("history_days") or 0) < 14:
        notes.insert(0, f"SEASONALITY IS THIN: only {fr.get('history_days')} days of data; hour-of-day needs ~7+ days "
                        "and weekday patterns ~3+ weeks to be meaningful.")
    if not args.house and not args.group:
        notes.append("aggregated over all houses; use --group/--house to narrow.")
    emit(args, {"freshness": fr, "item": {"id": iid, "name": name}, **res, "notes": notes},
         [(f"{name or iid}: by hour of day", res["by_hour"]), (f"{name or iid}: by weekday", res["by_weekday"])], notes)


def _simple(fn_name, note):
    def run(cfg, args):
        an, con = _acon(cfg)
        kw = {"limit": args.limit}
        if hasattr(args, "include_thin"):
            kw["include_thin"] = args.include_thin
        if getattr(args, "group", None) is not None:
            kw["group_id"] = args.group
        rows = getattr(an, fn_name)(con, cfg, **kw)
        g = cfg.analysis
        guards = (f"noise guards: >= {g['min_sales_7d']} est. sales in 7d, >= {g['min_snapshots']} snapshots, "
                  f">= {g['min_listings']} avg listings" + (" (DISABLED: --include-thin)" if getattr(args, "include_thin", False) else ""))
        emit(args, {"freshness": an.freshness(con), "fees": cfg.fees, "rows": rows},
             [(None, rows)], [note, guards, _fees_note(cfg)])
    return run


cmd_deals = _simple("deals", "listings at least deal_discount under the 7d market price (median hourly p10); "
                    "profit_after_fees_g assumes resale at that price, capped at 7d sales volume.")
cmd_arbitrage = _simple("arbitrage", "buy on buy_house now, sell on sell_house (same market group) at min(7d market, "
                        "current lowest). Alliance<->Horde moves go through Blackwater and pay its cut on the buy price; "
                        "you need a character on each side. Groups come from config.toml [houses] (UNVERIFIED guess).")
cmd_vendor = _simple("vendor_flips", "buyout below vendor sell price: buy and sell to any vendor; no AH cut applies. "
                     "vendor_price_source UNVERIFIED = price from a classic namespace (item missing in Forever's); "
                     "check the vendor price in-game first.")
cmd_movers = _simple("movers", "median p10 over the last 24h vs the 7 days before. 'thin' rows are low-volume.")
cmd_volatile = _simple("volatile", "typical daily low/high of hourly p10 (days with >=12 snapshots); hours are local time.")


def cmd_sql(cfg, args):
    an, con = _acon(cfg)
    rows = an.run_sql(con, args.query)
    if args.json:
        print(json.dumps(rows, default=str, indent=1))
    else:
        print_table(rows)


def cmd_launchd(cfg, args):
    from .launchd import install, status, uninstall
    {"install": install, "uninstall": uninstall, "status": status}[args.action](cfg)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="ah", description="WoW: Forever auction house tracker (personal use)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        sp.add_argument("--json", action="store_true", help="JSON output")
        return sp

    add("probe", cmd_probe, "discover/verify API endpoints, save fixtures")
    add("collect", cmd_collect, "fetch all houses once (what launchd runs hourly)")
    add("rebuild-sales", cmd_rebuild_sales, "recompute estimated sales from retained raw snapshots")
    sp = add("items", cmd_items, "fetch missing item metadata")
    sp.add_argument("--limit", type=int)
    sp = add("health", cmd_health, "last fetch per house, gaps, errors")
    sp.add_argument("--hours", type=int, default=48)
    sp = add("retention", cmd_retention, "delete data older than the retention window")
    sp.add_argument("--days", type=int)
    sp.add_argument("--vacuum", action="store_true")
    sp = add("price", cmd_price, "current and historical price of an item per house")
    sp.add_argument("item")
    sp.add_argument("--group", type=int, help="market group id (config.toml [houses])")
    sp.add_argument("--max-matches", type=int, default=3)
    sp = add("seasonality", cmd_seasonality, "price and sales by local hour and weekday")
    sp.add_argument("item")
    sp.add_argument("--group", type=int, help="market group id (config.toml [houses])")
    sp.add_argument("--house", type=int)
    for name, fn, h, thin in (
        ("deals", cmd_deals, "listings well under their recent market price", True),
        ("arbitrage", cmd_arbitrage, "cross-house price gaps within a market group, after fees", True),
        ("vendor-flips", cmd_vendor, "listings priced under vendor sell value", False),
        ("movers", cmd_movers, "biggest price changes (24h vs prior 7d)", True),
        ("volatile", cmd_volatile, "items with big intraday swings and real volume", True),
    ):
        sp = add(name, fn, h)
        sp.add_argument("--limit", type=int, default=25)
        if thin:
            sp.add_argument("--include-thin", action="store_true", help="disable noise guards")
        sp.add_argument("--group", type=int, help="market group id (config.toml [houses])")
    sp = add("sql", cmd_sql, "run a DuckDB query against the analysis views")
    sp.add_argument("query")
    sp = add("launchd", cmd_launchd, "install/uninstall/status of the hourly launchd jobs")
    sp.add_argument("action", choices=["install", "uninstall", "status"])

    args = p.parse_args(argv)
    cfg = load_config()
    t0 = time.time()
    args.fn(cfg, args)
    if not getattr(args, "json", False) and args.cmd not in ("collect", "probe", "retention", "items", "launchd", "rebuild-sales"):
        print(f"({time.time() - t0:.1f}s)", file=sys.stderr)


if __name__ == "__main__":
    main()
