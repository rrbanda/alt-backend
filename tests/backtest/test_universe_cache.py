"""build_candidates must read each yearly cache file once, not once per simulated day.

Regression: it re-read and row-iterated a year of prefilter + two years of opening5 for
every day of every arm (~20 s/day), so a 3-corner x 2-arm experiment projected ~25 h and
the nightly runner aborted on its deadline. Synthetic data only.
"""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from backtest import universe


@pytest.fixture()
def data_root(tmp_path, monkeypatch):
    for sub, yr in (("prefilter", 2030), ("opening5", 2029), ("opening5", 2030)):
        (tmp_path / sub).mkdir(exist_ok=True)
        (tmp_path / sub / f"{yr}.parquet").write_bytes(b"x")   # exists()/stat() only
    import backtest.cache as cache
    monkeypatch.setattr(cache, "DATA_ROOT", tmp_path)
    universe._prefilter_by_date.cache_clear()
    universe._opening5_lookup.cache_clear()
    return tmp_path


def test_each_cache_file_is_read_once_across_days(data_root, monkeypatch):
    reads: list[str] = []
    days = [date(2030, 1, 2), date(2030, 1, 3), date(2030, 1, 6)]

    def fake_read(path):
        reads.append(f"{path.parent.name}/{path.name}")
        if path.parent.name == "prefilter":
            return pd.DataFrame([{"date": d.isoformat(), "symbol": "AAAA", "atr14": 1.0,
                                  "adv14": 1e6, "prior_close": 10.0} for d in days])
        return pd.DataFrame([{"date": d.isoformat(), "symbol": "AAAA", "volume": 1000,
                              "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.4}
                             for d in days])

    import backtest.cache as cache
    monkeypatch.setattr(cache, "read_parquet", fake_read)
    from backtest.experiment_catalog import build_run_config
    params = build_run_config({}, start=days[0], end=days[-1], name="t").params
    for d in days * 3:                                   # many days, many "arms"
        universe.build_candidates(d, params)
    assert sorted(reads) == ["opening5/2029.parquet", "opening5/2030.parquet",
                             "prefilter/2030.parquet"]


def test_rewritten_file_is_reread(data_root, monkeypatch):
    import os

    calls = {"n": 0}

    def fake_read(path):
        calls["n"] += 1
        return pd.DataFrame([{"date": "2030-01-02", "symbol": "AAAA", "atr14": 1.0,
                              "adv14": 1e6, "prior_close": 10.0}])

    import backtest.cache as cache
    monkeypatch.setattr(cache, "read_parquet", fake_read)
    p = data_root / "prefilter" / "2030.parquet"
    universe._prefilter_by_date(str(p), p.stat().st_mtime_ns)
    universe._prefilter_by_date(str(p), p.stat().st_mtime_ns)
    assert calls["n"] == 1
    os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 1_000_000))
    universe._prefilter_by_date(str(p), p.stat().st_mtime_ns)
    assert calls["n"] == 2
