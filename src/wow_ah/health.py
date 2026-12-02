"""Collector health: last successful fetch per house and feed, gaps, recent errors."""

from __future__ import annotations

import subprocess
import time

GAP_SECONDS = 90 * 60  # snapshots are published ~hourly; anything over 90 min between snapshots is a gap


def health(con, window_hours: int = 48) -> dict:
    now = int(time.time())
    since = now - window_hours * 3600
    houses = con.execute(
        "SELECT house_id, name, faction, group_id, group_label FROM houses ORDER BY group_id, house_id"
    ).fetchall()
    kinds = [k for (k,) in con.execute("SELECT DISTINCT kind FROM fetch_log ORDER BY kind")] or ["auctions"]
    out_h = []
    for h in houses:
        for kind in kinds:
            key = (h["house_id"], kind)
            ok = con.execute(
                "SELECT MAX(attempted_at) FROM fetch_log WHERE house_id=? AND kind=? "
                "AND status IN ('new','unchanged','not_modified')", key).fetchone()[0]
            last_err = con.execute(
                "SELECT attempted_at, error FROM fetch_log WHERE house_id=? AND kind=? AND status='error' "
                "ORDER BY attempted_at DESC LIMIT 1", key).fetchone()
            last = con.execute(
                "SELECT ts, n_auctions FROM snapshots WHERE house_id=? AND kind=? ORDER BY ts DESC LIMIT 1", key
            ).fetchone()
            n_total = con.execute("SELECT COUNT(*) FROM snapshots WHERE house_id=? AND kind=?", key).fetchone()[0]
            snaps = [r[0] for r in con.execute(
                "SELECT ts FROM snapshots WHERE house_id=? AND kind=? AND ts>=? ORDER BY ts", (*key, since))]
            before = con.execute(
                "SELECT MAX(ts) FROM snapshots WHERE house_id=? AND kind=? AND ts<?", (*key, since)).fetchone()[0]
            empty = last is not None and last["n_auctions"] == 0
            gaps = []
            if not empty:
                seq = ([before] if before is not None else []) + snaps + [now]
                for a, b in zip(seq, seq[1:]):
                    if b - a > GAP_SECONDS:
                        gaps.append({"from": a, "to": b if b != now else None, "hours": round((b - a) / 3600, 1)})
            out_h.append({
                "group_id": h["group_id"], "group": h["group_label"], "house_id": h["house_id"], "house": h["name"],
                "faction": h["faction"], "kind": kind, "empty": empty,
                "auctions_now": None if last is None else last["n_auctions"],
                "last_ok_fetch_min_ago": None if ok is None else round((now - ok) / 60),
                "last_new_snapshot_min_ago": None if last is None else round((now - last["ts"]) / 60),
                "snapshots_total": n_total,
                f"snapshots_{window_hours}h": len(snaps),
                "gaps": gaps,
                "last_error": None if last_err is None else {"min_ago": round((now - last_err[0]) / 60),
                                                             "error": last_err[1]},
            })
    runs = [dict(r) for r in con.execute(
        "SELECT run_id, started_at, finished_at, status, n_new, n_unchanged, n_errors, note FROM runs "
        "ORDER BY run_id DESC LIMIT 5").fetchall()]
    for r in runs:
        r["min_ago"] = round((now - r["started_at"]) / 60)
    items = con.execute("SELECT COUNT(*), SUM(status='missing'), SUM(source_ns <> 'static-forever-eu') FROM items").fetchone()
    unknown = con.execute(
        "SELECT COUNT(DISTINCT s.item_id) FROM item_stats s LEFT JOIN items i USING (item_id) WHERE i.item_id IS NULL"
    ).fetchone()[0]
    return {
        "now": now,
        "houses": out_h,
        "recent_runs": runs,
        "items_cached": items[0],
        "items_missing_in_api": items[1] or 0,
        "items_from_fallback_namespace": items[2] or 0,
        "items_without_metadata": unknown,
        "launchd": launchd_status(),
    }


def launchd_status() -> dict:
    out = {}
    try:
        txt = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        return {"error": "launchctl unavailable"}
    for label in ("com.wow-ah.collect", "com.wow-ah.retention"):
        line = next((ln for ln in txt.splitlines() if ln.endswith(label)), None)
        if line is None:
            out[label] = "not loaded"
        else:
            pid, status, _ = line.split("\t")
            out[label] = f"loaded (last exit {status}{', running pid ' + pid if pid != '-' else ''})"
    return out
