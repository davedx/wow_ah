from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).parent))

from wow_ah.config import load_config  # noqa: E402


@pytest.fixture
def tmp_root(tmp_path) -> Path:
    shutil.copy(ROOT / "config.toml", tmp_path / "config.toml")
    return tmp_path


@pytest.fixture
def cfg(tmp_root):
    return load_config(tmp_root)


@pytest.fixture(scope="session")
def simulated(tmp_path_factory):
    """8.5 days of hourly snapshots for 3 houses collected through the real Collector with a fake API."""
    from fakes import FakeClient, Market

    from wow_ah.collect import Collector

    root = tmp_path_factory.mktemp("sim")
    shutil.copy(ROOT / "config.toml", root / "config.toml")
    cfg = load_config(root)
    market = Market(seed=7)
    client = FakeClient(market)
    col = Collector(cfg, client=client)
    results = []
    for _ in range(int(8.5 * 24)):
        results.append(col.run())
        market.step(1.0)
    return {"cfg": cfg, "market": market, "client": client, "collector": col, "results": results}
