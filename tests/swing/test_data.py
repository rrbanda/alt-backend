"""ALT-SWING-01 data hygiene: survivorship supplement, reused tickers, duplicates, splits,
non-common securities, dividends and benchmark total returns."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from backtest.swing import data as d
from backtest.swing.supplement import (
    CURATED_FAILURES,
    NO_CUTOFF,
    Delisting,
    from_reference,
    merge,
    parse_corporate_actions,
)


def _rows(symbol: str, dates: list[str], closes: list[float], volume: int = 1000) -> pd.DataFrame:
    return pd.DataFrame({"symbol": symbol, "date": pd.to_datetime(dates), "open": closes,
                         "high": closes, "low": closes, "close": closes, "volume": float(volume)})


def test_parse_corporate_actions_maps_each_type() -> None:
    payload = {"corporate_actions": {
        "cash_mergers": [{"acquiree_symbol": "aaww", "effective_date": "2023-03-17"}],
        "name_changes": [{"old_symbol": "FB", "new_symbol": "META", "process_date": "2022-06-09"}],
        "stock_mergers": [{"acquiree_symbol": "PXD", "acquirer_symbol": "XOM",
                           "effective_date": "2024-05-03"}],
        "cash_dividends": [{"symbol": "X"}],
    }}
    recs = {r.symbol: r for r in parse_corporate_actions(payload)}
    assert recs["AAWW"] == Delisting("AAWW", date(2023, 3, 17), "cash_merger", None)
    assert recs["FB"].successor == "META" and recs["FB"].kind == "name_change"
    assert recs["PXD"].successor == "XOM"
    assert "X" not in recs


def test_merge_keeps_earliest_and_curated_failures_win() -> None:
    recs = [Delisting("ABC", date(2024, 1, 2), "name_change"),
            Delisting("ABC", date(2020, 1, 2), "cash_merger"),
            Delisting("SIVB", date(2030, 1, 1), "cash_merger")]
    out = merge(recs)
    assert out["ABC"].last_date == date(2020, 1, 2)
    assert out["SIVB"].last_date == CURATED_FAILURES["SIVB"]
    assert set(CURATED_FAILURES) <= set(out)


def test_from_reference_dated_and_undated() -> None:
    ref = {"corporate_actions": {"AAA": "2021-05-01"}, "curated": ["BBB", "MON"],
           "curated_effective_dates": {"MON": "2018-06-07"}}
    out = {r.symbol: r.last_date for r in from_reference(ref)}
    assert out == {"AAA": date(2021, 5, 1), "MON": date(2018, 6, 7), "BBB": NO_CUTOFF}


def test_reused_ticker_split_only_on_a_break() -> None:
    adj = pd.concat([
        _rows("OLD", ["2023-01-03", "2023-01-04", "2023-03-01"], [10.0, 10.0, 80.0]),  # gap+jump
        _rows("SAME", ["2023-01-03", "2023-01-04", "2023-01-05"], [10.0, 10.0, 10.1]),
    ], ignore_index=True)
    raw = adj[["symbol", "date", "close"]].copy()
    out, out_raw, renamed = d.split_reused_tickers(adj, raw,
                                                   {"OLD": "2023-01-04", "SAME": "2023-01-04"})
    assert renamed == ["OLD~2023-01-04"]
    assert list(out.loc[out["symbol"] == "OLD~2023-01-04", "close"]) == [10.0, 10.0]
    assert list(out.loc[out["symbol"] == "OLD", "close"]) == [80.0]
    assert (out_raw["symbol"] == "OLD~2023-01-04").sum() == 2
    assert (out["symbol"] == "SAME").sum() == 3


def test_duplicate_series_drops_shorter_alias() -> None:
    days = [f"2023-01-0{i}" for i in range(2, 9)]
    adj = pd.concat([_rows("NEW", days, [float(i) for i in range(7)]),
                     _rows("OLDT", days[:5], [float(i) for i in range(5)]),
                     _rows("OTHER", days, [float(i) + 0.5 for i in range(7)])], ignore_index=True)
    assert d.duplicate_series(adj) == ["OLDT"]


def test_split_rows_detects_ratio_change() -> None:
    adj = np.array([[10.0], [10.0], [10.0], [10.0]])
    raw = np.array([[20.0], [20.0], [10.0], [10.0]])   # 2:1 split on row 2
    assert d.split_rows(adj, raw) == {0: {2}}


def test_non_common_by_suffix() -> None:
    syms = {"CCIV.WS", "NEE.PRR", "DWACW", "QRTEP", "QRTEA", "BRK.B", "SRNEQ", "SNOW"}
    assert d.non_common(syms) == {"CCIV.WS", "NEE.PRR", "DWACW", "QRTEP"}


def test_total_returns_add_dividends_on_ex_date() -> None:
    dates = pd.DatetimeIndex(pd.to_datetime(["2023-01-03", "2023-01-04", "2023-01-05"]))
    adj = pd.concat([_rows(s, ["2023-01-03", "2023-01-04", "2023-01-05"], [100.0, 100.0, 101.0])
                     for s in d.BENCHMARKS], ignore_index=True)
    div = pd.DataFrame({"symbol": ["SPY"], "ex_date": ["2023-01-04"], "rate": [1.0]})
    tr = d.total_returns(adj, div, dates)
    assert tr["SPY"].tolist() == pytest.approx([0.0, 0.01, 0.01])
    assert tr["BIL"].tolist() == pytest.approx([0.0, 0.0, 0.01])


def test_stock_dividends_scale_to_split_adjusted_shares(tmp_path: Path) -> None:
    dates = pd.DatetimeIndex(pd.to_datetime(["2023-01-03", "2023-01-04"]))
    pd.DataFrame({"symbol": ["AAA", "OLD"], "ex_date": ["2023-01-04", "2023-01-04"],
                  "rate": [1.0, 2.0]}).to_parquet(tmp_path / "div.parquet")
    adj = np.array([[50.0, 10.0], [50.0, 10.0]])
    raw = np.array([[100.0, 10.0], [100.0, 10.0]])   # AAA later split 2:1
    out = d.stock_dividends(tmp_path / "div.parquet", ["AAA", "OLD~2023-01-03"], dates, adj, raw)
    assert out == {0: {1: 0.5}}        # OLD's dividend is after its cutoff
    assert d.stock_dividends(tmp_path / "missing.parquet", ["AAA"], dates, adj, raw) == {}
