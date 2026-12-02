"""launchd user agents: hourly collector, daily retention.

Plists are written to ~/Library/LaunchAgents (and a copy to ./launchd/ for reference).
If the Mac is asleep at the scheduled time, launchd runs the job once on wake.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

AGENTS = Path.home() / "Library" / "LaunchAgents"


def _jobs(cfg) -> dict[str, dict]:
    root = cfg.root
    ah = str(root / ".venv" / "bin" / "ah")
    sched = cfg.raw.get("schedule", {})
    minutes = [int(m) for m in sched.get("collect_minutes", [sched.get("collect_minute", 7)])]
    r_hour, r_min = int(sched.get("retention_hour", 4)), int(sched.get("retention_minute", 23))
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "WOW_AH_ROOT": str(root)}
    logs = cfg.log_dir
    return {
        "com.wow-ah.collect": {
            "Label": "com.wow-ah.collect",
            "ProgramArguments": [ah, "collect"],
            "WorkingDirectory": str(root),
            "EnvironmentVariables": env,
            "StartCalendarInterval": [{"Minute": m} for m in minutes],
            "StandardOutPath": str(logs / "launchd-collect.out.log"),
            "StandardErrorPath": str(logs / "launchd-collect.err.log"),
            "ProcessType": "Background",
            "LowPriorityIO": True,
        },
        "com.wow-ah.retention": {
            "Label": "com.wow-ah.retention",
            "ProgramArguments": [ah, "retention"],
            "WorkingDirectory": str(root),
            "EnvironmentVariables": env,
            "StartCalendarInterval": {"Hour": r_hour, "Minute": r_min},
            "StandardOutPath": str(logs / "launchd-retention.out.log"),
            "StandardErrorPath": str(logs / "launchd-retention.err.log"),
            "ProcessType": "Background",
            "LowPriorityIO": True,
        },
    }


def _domain() -> str:
    return f"gui/{os.getuid()}"


def install(cfg) -> None:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    AGENTS.mkdir(parents=True, exist_ok=True)
    (cfg.root / "launchd").mkdir(exist_ok=True)
    if not (cfg.root / ".venv" / "bin" / "ah").exists():
        raise SystemExit("run `uv sync` first so .venv/bin/ah exists")
    for label, job in _jobs(cfg).items():
        dest = AGENTS / f"{label}.plist"
        data = plistlib.dumps(job)
        (cfg.root / "launchd" / f"{label}.plist").write_bytes(data)
        subprocess.run(["launchctl", "bootout", _domain(), str(dest)], capture_output=True)
        dest.write_bytes(data)
        r = subprocess.run(["launchctl", "bootstrap", _domain(), str(dest)], capture_output=True, text=True)
        print(f"{label}: {'loaded' if r.returncode == 0 else 'FAILED ' + r.stderr.strip()} ({dest})")


def uninstall(cfg) -> None:
    for label in _jobs(cfg):
        dest = AGENTS / f"{label}.plist"
        subprocess.run(["launchctl", "bootout", _domain(), str(dest)], capture_output=True)
        if dest.exists():
            dest.unlink()
        print(f"{label}: removed")


def status(cfg) -> None:
    for label in _jobs(cfg):
        r = subprocess.run(["launchctl", "print", f"{_domain()}/{label}"], capture_output=True, text=True)
        if r.returncode != 0:
            print(f"{label}: not loaded")
            continue
        keep = [ln.strip() for ln in r.stdout.splitlines()
                if any(k in ln for k in ("state =", "last exit code", "runs =", "path ="))]
        print(f"{label}: " + "; ".join(keep[:5]))
