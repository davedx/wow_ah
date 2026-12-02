"""Config loading: config.toml for settings, .env for secrets."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(os.environ.get("WOW_AH_ROOT", Path(__file__).resolve().parents[2]))


def load_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


@dataclass
class Config:
    root: Path
    raw: dict = field(default_factory=dict)

    @property
    def api(self) -> dict:
        return self.raw["api"]

    @property
    def fees(self) -> dict:
        """Fee settings, with faction_deposit_rate / neutral_deposit_rate derived for the chosen listing duration."""
        f = dict(self.raw["fees"])
        by_hours = f.get("deposit_rate_by_hours")
        if by_hours:
            hours = str(f.get("listing_hours", 24))
            if hours not in by_hours:
                raise SystemExit(f"config.toml [fees] listing_hours={hours} not in deposit_rate_by_hours {list(by_hours)}")
            f["faction_deposit_rate"] = float(by_hours[hours])
            f["neutral_deposit_rate"] = float(by_hours[hours]) * float(f.get("neutral_deposit_multiplier", 5))
        return f

    @property
    def analysis(self) -> dict:
        return self.raw["analysis"]

    @property
    def collector(self) -> dict:
        return self.raw.get("collector", {})

    @property
    def retention_days(self) -> int:
        return int(self.raw.get("retention", {}).get("days", 30))

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ah.db"

    @property
    def log_dir(self) -> Path:
        return self.root / "logs"

    def credentials(self) -> tuple[str, str]:
        env = load_dotenv(self.root / ".env")
        cid = os.environ.get("BNET_CLIENT_ID") or env.get("BNET_CLIENT_ID", "")
        sec = os.environ.get("BNET_CLIENT_SECRET") or env.get("BNET_CLIENT_SECRET", "")
        if not cid or not sec:
            raise SystemExit(
                f"Missing Battle.net credentials. Copy .env.example to {self.root / '.env'} "
                "and set BNET_CLIENT_ID / BNET_CLIENT_SECRET."
            )
        return cid, sec


def load_config(root: Path | None = None) -> Config:
    root = Path(root or ROOT)
    with open(root / "config.toml", "rb") as f:
        raw = tomllib.load(f)
    return Config(root=root, raw=raw)
