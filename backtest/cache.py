"""Parquet cache and manifest for the backtest data layer.

Design:
- Prices are stored as strings so they round-trip exactly to/from ``Decimal``.
- Writes are atomic: data goes to a temp file, then renamed into place.
- ``Manifest`` tracks which date/year chunks have been fetched so downloads
  resume without re-fetching completed work.
- ``--force`` semantics: ``Manifest.force_range`` marks a range incomplete
  so the downloader re-fetches it.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

# Root directory for all cached data files. Set via environment variable
# BACKTEST_DATA_DIR to override (useful in tests).
DATA_ROOT = Path(os.environ.get("BACKTEST_DATA_DIR", "backtest_data"))
MANIFEST_PATH = DATA_ROOT / "manifest.json"


# ---------------------------------------------------------------------------
# Parquet I/O
# ---------------------------------------------------------------------------


def write_parquet(df: pd.DataFrame, path: Path) -> None:
    """Write DataFrame to Parquet atomically (temp file → rename).

    Price columns should already be string-typed before calling this function.
    The caller is responsible for type correctness.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp.parquet")
    try:
        os.close(fd)
        df.to_parquet(tmp, index=False, engine="pyarrow")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_parquet(path: Path) -> pd.DataFrame:
    """Read a Parquet file. Raises FileNotFoundError if absent."""
    return pd.read_parquet(path, engine="pyarrow")


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


class Manifest:
    """Persistent JSON manifest tracking download completion.

    Schema:
    ``{dataset: {key: {"status": "complete", "requests": n, "fetched_at": iso}}}``

    ``key`` is typically a year string ("2024") for daily bars or an ISO date
    string ("2024-01-15") for per-day datasets.
    """

    def __init__(self, path: Path = MANIFEST_PATH) -> None:
        self._path = path
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self._path.exists():
            try:
                with open(self._path) as f:
                    self._data = json.load(f)
            except (json.JSONDecodeError, OSError):
                self._data = {}
        else:
            self._data = {}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, suffix=".tmp.json")
        try:
            os.close(fd)
            with open(tmp, "w") as f:
                json.dump(self._data, f, indent=2)
            os.replace(tmp, self._path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def is_complete(self, dataset: str, key: str) -> bool:
        """True if this dataset+key was successfully downloaded."""
        entry = self._data.get(dataset, {}).get(key)
        return isinstance(entry, dict) and entry.get("status") == "complete"

    def mark_complete(self, dataset: str, key: str, requests: int = 0,
                      extra: dict[str, Any] | None = None) -> None:
        """Record a successful download (``extra``: additional JSON fields)."""
        self._data.setdefault(dataset, {})[key] = {
            **(extra or {}),
            "status": "complete",
            "requests": requests,
            "fetched_at": datetime.now(UTC).isoformat(),
        }
        self._save()

    def clear(self, dataset: str, key: str) -> None:
        """Remove a manifest entry so the downloader re-fetches it."""
        if dataset in self._data and key in self._data[dataset]:
            del self._data[dataset][key]
            self._save()

    def force_range(self, dataset: str, start: date, end: date) -> None:
        """Mark every date/year key in [start, end] as incomplete.

        Covers both per-year keys ("2024") and per-day keys ("2024-01-15").
        The downloader will re-fetch any cleared key.
        """
        years = set(range(start.year, end.year + 1))
        for yr in years:
            self.clear(dataset, str(yr))

        d = start
        while d <= end:
            self.clear(dataset, d.isoformat())
            # advance one day
            d = date.fromordinal(d.toordinal() + 1)

    def all_keys(self, dataset: str) -> list[str]:
        """Return all known keys for a dataset."""
        return list(self._data.get(dataset, {}).keys())

    def total_requests(self) -> int:
        """Sum of all recorded request counts across all datasets."""
        total = 0
        for ds in self._data.values():
            for entry in ds.values():
                if isinstance(entry, dict):
                    total += int(entry.get("requests", 0))
        return total
