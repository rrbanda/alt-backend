"""Tests for backtest/cache.py."""
from __future__ import annotations

import importlib.util
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from backtest.cache import Manifest, read_parquet, write_parquet

# Marker applied to tests that call write_parquet/read_parquet. Those functions
# require pyarrow; skip gracefully when the backtest extra is not installed.
_pyarrow_available = importlib.util.find_spec("pyarrow") is not None
needs_pyarrow = pytest.mark.skipif(
    not _pyarrow_available,
    reason="pyarrow not installed — run: pip install -e '.[backtest]'",
)

# ---------------------------------------------------------------------------
# Parquet round-trip
# ---------------------------------------------------------------------------


@needs_pyarrow
def test_decimal_roundtrip_exact(tmp_path: Path) -> None:
    """Prices stored as strings must round-trip exactly to Decimal."""
    prices = ["150.1234", "0.0001", "99999.9999", "1.00"]
    df = pd.DataFrame({
        "symbol": ["AAPL"] * 4,
        "price": prices,  # stored as strings
        "volume": [1000, 2000, 3000, 4000],
    })
    path = tmp_path / "test.parquet"
    write_parquet(df, path)
    df2 = read_parquet(path)
    for orig, loaded in zip(prices, df2["price"].tolist(), strict=True):
        assert Decimal(str(loaded)) == Decimal(orig), (
            f"Round-trip failed: {orig!r} → {loaded!r}"
        )


@needs_pyarrow
def test_write_parquet_creates_parent_dirs(tmp_path: Path) -> None:
    df = pd.DataFrame({"x": [1, 2]})
    path = tmp_path / "nested" / "dir" / "data.parquet"
    write_parquet(df, path)
    assert path.exists()


def test_read_parquet_raises_on_missing(tmp_path: Path) -> None:
    with pytest.raises(OSError):  # FileNotFoundError or OSError
        read_parquet(tmp_path / "nonexistent.parquet")


@needs_pyarrow
def test_write_parquet_is_atomic_no_partial_on_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the write fails mid-way, the destination file must not be left as partial."""
    df = pd.DataFrame({"x": [1, 2, 3]})
    dest = tmp_path / "output.parquet"

    # Patch os.replace to simulate a failure after the temp file is written
    replace_called = []

    def failing_replace(src: str, dst: str) -> None:  # type: ignore[override]
        replace_called.append((src, dst))
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(OSError, match="simulated"):
        write_parquet(df, dest)

    # Destination must not exist
    assert not dest.exists()

    # Temp file should have been cleaned up
    if replace_called:
        tmp_src = replace_called[0][0]
        assert not Path(tmp_src).exists(), f"Temp file not cleaned: {tmp_src}"


@needs_pyarrow
def test_read_write_roundtrip_int_and_string(tmp_path: Path) -> None:
    df = pd.DataFrame({
        "date": ["2024-01-02", "2024-01-03"],
        "symbol": ["AAPL", "TSLA"],
        "close": ["150.00", "250.50"],
        "volume": [1_000_000, 500_000],
    })
    path = tmp_path / "data.parquet"
    write_parquet(df, path)
    df2 = read_parquet(path)
    assert list(df2["symbol"]) == ["AAPL", "TSLA"]
    assert list(df2["volume"]) == [1_000_000, 500_000]


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_complete_false_initially(tmp_path: Path) -> None:
    m = Manifest(tmp_path / "manifest.json")
    assert not m.is_complete("daily", "2024")


def test_manifest_mark_complete(tmp_path: Path) -> None:
    m = Manifest(tmp_path / "manifest.json")
    m.mark_complete("daily", "2024", requests=42)
    assert m.is_complete("daily", "2024")


def test_manifest_persists_across_instances(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    m1 = Manifest(path)
    m1.mark_complete("opening5", "2024-01-15", requests=5)

    m2 = Manifest(path)
    assert m2.is_complete("opening5", "2024-01-15")


def test_manifest_clear_makes_incomplete(tmp_path: Path) -> None:
    m = Manifest(tmp_path / "manifest.json")
    m.mark_complete("daily", "2023")
    assert m.is_complete("daily", "2023")
    m.clear("daily", "2023")
    assert not m.is_complete("daily", "2023")


def test_manifest_force_range_clears_years(tmp_path: Path) -> None:
    m = Manifest(tmp_path / "manifest.json")
    m.mark_complete("daily", "2022")
    m.mark_complete("daily", "2023")
    m.force_range("daily", date(2022, 6, 1), date(2023, 3, 31))
    assert not m.is_complete("daily", "2022")
    assert not m.is_complete("daily", "2023")


def test_manifest_force_range_clears_dates(tmp_path: Path) -> None:
    m = Manifest(tmp_path / "manifest.json")
    m.mark_complete("opening5", "2024-01-10")
    m.mark_complete("opening5", "2024-01-11")
    m.mark_complete("opening5", "2024-01-15")
    m.force_range("opening5", date(2024, 1, 10), date(2024, 1, 11))
    assert not m.is_complete("opening5", "2024-01-10")
    assert not m.is_complete("opening5", "2024-01-11")
    assert m.is_complete("opening5", "2024-01-15")  # outside range


def test_manifest_resume_skips_completed(tmp_path: Path) -> None:
    """Simulates downloader checking manifest before fetching."""
    m = Manifest(tmp_path / "manifest.json")
    fetched: list[str] = []

    for year in ["2022", "2023", "2024"]:
        if m.is_complete("daily", year):
            continue
        fetched.append(year)
        m.mark_complete("daily", year)

    assert fetched == ["2022", "2023", "2024"]

    fetched2: list[str] = []
    m2 = Manifest(tmp_path / "manifest.json")
    for year in ["2022", "2023", "2024"]:
        if m2.is_complete("daily", year):
            continue
        fetched2.append(year)

    assert fetched2 == [], "Should skip all already-completed years"


def test_manifest_total_requests(tmp_path: Path) -> None:
    m = Manifest(tmp_path / "manifest.json")
    m.mark_complete("daily", "2022", requests=100)
    m.mark_complete("daily", "2023", requests=200)
    m.mark_complete("opening5", "2024-01-02", requests=10)
    assert m.total_requests() == 310


def test_manifest_write_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If the manifest write fails, the existing manifest must be unchanged."""
    path = tmp_path / "manifest.json"
    m = Manifest(path)
    m.mark_complete("daily", "2020")  # initial write succeeds

    real_replace = os.replace
    call_count = [0]

    def failing_replace(src: str, dst: str) -> None:  # type: ignore[override]
        call_count[0] += 1
        if call_count[0] > 1:
            raise OSError("disk full")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)

    try:
        m.mark_complete("daily", "2021")
    except OSError:
        pass

    # Re-load and confirm original data is intact
    m2 = Manifest(path)
    assert m2.is_complete("daily", "2020")
