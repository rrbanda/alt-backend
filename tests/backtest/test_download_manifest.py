"""download_minute_extra records every rewritten day in the manifest (data digest input)."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from backtest import download
from backtest.cache import Manifest, write_parquet

# Parquet I/O needs the optional `backtest` extra; CI's unit job installs without it.
pytest.importorskip("pyarrow")


class FakeClient:
    def get_bars(self, symbols: list[str], **kw: Any) -> dict[str, list[dict[str, Any]]]:
        return {s: [{"t": "2022-01-03T14:30:00Z", "o": 1, "h": 2, "l": 1, "c": 2, "v": 10,
                     "n": 1, "vw": 1.5}] for s in symbols}


def test_minute_extra_updates_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(download, "MINUTE_DIR", tmp_path / "minute")
    existing = pd.DataFrame([{"symbol": "AAA", "ts": "2022-01-03T14:30:00Z", "open": "1",
                              "high": "1", "low": "1", "close": "1", "volume": 1,
                              "trade_count": 1, "vwap": "1"}])
    write_parquet(existing, tmp_path / "minute" / "2022" / "2022-01-03.parquet")
    manifest = Manifest(tmp_path / "manifest.json")
    n = download.download_minute_extra(FakeClient(), date(2022, 1, 3), date(2022, 1, 3),
                                       lambda d: ["AAA", "BBB"], manifest=manifest)
    assert n == 1
    entry = json.loads((tmp_path / "manifest.json").read_text())["minute_extra"]["2022-01-03"]
    assert entry["status"] == "complete" and entry["symbols_added"] == ["BBB"]
    assert entry["rows"] == 2 and entry["requests"] == 1
    # nothing missing → no rewrite, manifest untouched
    before = (tmp_path / "manifest.json").read_text()
    download.download_minute_extra(FakeClient(), date(2022, 1, 3), date(2022, 1, 3),
                                   lambda d: ["AAA", "BBB"], manifest=manifest)
    assert (tmp_path / "manifest.json").read_text() == before
