"""Collector health: last successful fetch per house, gaps, recent errors."""

from __future__ import annotations

import subprocess
import time

GAP_SECONDS = 90 * 60  # snapshots are ~hourly; anything over 90 min is a gap


def health(con, window_hours: int = 48) -> dict:
    now = int(time.time())
    since = now - window_hours * 3600
    houses = con.execute(
        "SELECT h.ruleset_id, r.name AS ruleset, h.house_id, h.name, h.faction FROM houses h "
        "LEFT JOIN rulesets r USING (ruleset_id) ORDER BY h.ruleset_id, h.house_id"
    ).fetchall()
    out_h = []
    for h in houses:
        key = (h["ruleset_id"], h["house_id"])
        ok = con.execute(
            "SELECT MAX(attempted_at) FROM fetch_log WHERE ruleset_id=? AND house_id=? "
            "AND status IN ('new','unchanged','not_modified')", key).fetchone()[0]
        last_err = con.execute(
            "SELECT attempted_at, error FROM fetch_log WHERE ruleset_id=? AND house_id=? AND status='error' "
            "ORDER BY attempted_at DESC LIMIT 1", key).fetchone()
        snaps = [r[0] for r in con.execute(
            "SELECT ts FROM snapshots WHERE ruleset_id=? AND house_id=? AND kind='auctions' AND ts>=? ORDER BY ts",
            (*key, since)).fetchall()]
        last_snap = con.execute(
            "SELECT MAX(ts), COUNT(*) FROM snapshots WHERE ruleset_id=? AND house_id=? AND kind='auctions'", key
        ).fetchone()
        before = con.execute(
            "SELECT MAX(ts) FROM snapshots WHERE ruleset_id=? AND house_id=? AND kind='auctions' AND ts<?",
            (*key, since)).fetchone()[0]
        gaps = []
        seq = ([before] if before is not None else []) + snaps + [now]
        for a, b in zip(seq, seq[1:]):
            if b - a > GAP_SECONDS:
                gaps.append({"from": a, "to": b if b != now else None, "hours": round((b - a) / 3600, 1)})
        out_h.append({
            "ruleset_id": h["ruleset_id"], "ruleset": h["ruleset"], "house_id": h["house_id"], "house": h["name"],
            "faction": h["faction"],
            "last_ok_fetch_min_ago": None if ok is None else round((now - ok) / 60),
            "last_new_snapshot_min_ago": None if last_snap[0] is None else round((now - last_snap[0]) / 60),
            "snapshots_total": last_snap[1],
            f"snapshots_{window_hours}h": len(snaps),
            "gaps": gaps,
            "last_error": None if last_err is None else {"min_ago": round((now - last_err[0]) / 60), "error": last_err[1]},
        })
    runs = [dict(r) for r in con.execute(
        "SELECT run_id, started_at, finished_at, status, n_new, n_unchanged, n_errors, note FROM runs "
        "ORDER BY run_id DESC LIMIT 5").fetchall()]
    for r in runs:
        r["min_ago"] = round((now - r["started_at"]) / 60)
    items = con.execute(
        "SELECT COUNT(*), SUM(status='missing') FROM items").fetchone()
    unknown = con.execute(
        "SELECT COUNT(DISTINCT s.item_id) FROM item_stats s LEFT JOIN items i USING (item_id) WHERE i.item_id IS NULL"
    ).fetchone()[0]
    return {
        "now": now,
        "houses": out_h,
        "recent_runs": runs,
        "items_cached": items[0],
        "items_missing_in_api": items[1] or 0,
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
