"""Tests for backtest/universe.py.

Uses a temporary DATA_ROOT with synthetic Parquet files.
"""
from __future__ import annotations

import importlib.util
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from backtest.config import StrategyParams

_pyarrow_available = importlib.util.find_spec("pyarrow") is not None
needs_pyarrow = pytest.mark.skipif(
    not _pyarrow_available,
    reason="pyarrow not installed — run: pip install -e '.[backtest]'",
)


def _params(**overrides: object) -> StrategyParams:
    defaults = dict(
        risk_per_trade=Decimal("0.01"),
        max_leverage=Decimal("4"),
        max_portfolio_risk=None,
        max_symbol_notional_pct=None,
        liquidity_cap_pct=None,
        cost_reserve_per_share=Decimal("0"),
        rvol_min=Decimal("1.0"),
        top_n=20,
        min_open_price=Decimal("5"),
        allow_long=True,
        allow_short=True,
        include_etf_floor=False,
    )
    defaults.update(overrides)
    return StrategyParams(**defaults)  # type: ignore[arg-type]


def _write_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False, engine="pyarrow")


def _make_pf_row(
    d: str, sym: str, atr: float = 1.0, adv: int = 2_000_000, prior_close: float = 50.0
) -> dict:  # type: ignore[type-arg]
    return {"date": d, "symbol": sym, "atr14": str(atr), "adv14": str(adv),
            "prior_close": str(prior_close)}


def _make_or_row(d: str, sym: str, volume: int = 50000,
                 o: str = "50.00", h: str = "51.00", lo: str = "49.00", c: str = "50.80") -> dict:
    return {"date": d, "symbol": sym, "volume": volume, "open": o, "high": h, "low": lo, "close": c}


@needs_pyarrow
def test_prefilter_no_lookahead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pre-filter for day d uses only bars dated < d.

    If we put a row for day d itself in the prefilter, it still works because
    the prefilter file represents data already computed without look-ahead.
    But universe.py reads prefilter[d] for the candidates on day d — that is correct:
    the prefilter was built from bars ending at d-1 (see download.py logic).
    So what we test here is that the RVOL baseline uses only dates < d.
    """
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    # Re-import to pick up the env var
    import importlib  # noqa: PLC0415

    import backtest.cache  # noqa: PLC0415
    importlib.reload(backtest.cache)

    d = date(2024, 1, 10)  # Wednesday
    d_iso = d.isoformat()
    year = d.year

    # Build prefilter with one symbol on d
    pf = pd.DataFrame([_make_pf_row(d_iso, "AAPL")])
    _write_parquet(pf, tmp_path / "prefilter" / f"{year}.parquet")

    # Build opening5 for d (the OR bar) + 14 prior sessions
    # 14 sessions before 2024-01-10 (starting from 2023-12-18 or so)
    # We provide exactly 14 prior sessions

    from backtest.calendar import trading_days  # noqa: PLC0415
    window_start = date.fromordinal(d.toordinal() - 30)
    prior_days = trading_days(window_start, date.fromordinal(d.toordinal() - 1))[-14:]

    rows = [_make_or_row(d_iso, "AAPL", volume=60000)]
    for pd_day in prior_days:
        rows.append(_make_or_row(pd_day.isoformat(), "AAPL", volume=50000))

    or5 = pd.DataFrame(rows)
    _write_parquet(or5, tmp_path / "opening5" / f"{year}.parquet")
    # Also write 2023 file for prior-year sessions
    rows_2023 = [r for r in rows if r["date"].startswith("2023")]
    if rows_2023:
        _write_parquet(pd.DataFrame(rows_2023), tmp_path / "opening5" / "2023.parquet")

    from backtest.universe import build_candidates  # noqa: PLC0415
    candidates = build_candidates(d, _params())
    # AAPL rvol = 60000 / mean(50000*14) = 60000/50000 = 1.2 >= 1.0
    # or_close=50.80 > or_open=50.00 → long
    assert len(candidates) >= 1
    assert candidates[0].symbol == "AAPL"
    assert candidates[0].side == "long"


@needs_pyarrow
def test_doji_excluded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Symbol where or_close == or_open (doji) is excluded."""
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib  # noqa: PLC0415

    import backtest.cache  # noqa: PLC0415
    importlib.reload(backtest.cache)

    d = date(2024, 1, 10)
    d_iso = d.isoformat()

    pf = pd.DataFrame([_make_pf_row(d_iso, "DOJI")])
    _write_parquet(pf, tmp_path / "prefilter" / "2024.parquet")

    from backtest.calendar import trading_days  # noqa: PLC0415
    window_start = date.fromordinal(d.toordinal() - 30)
    prior_days = trading_days(window_start, date.fromordinal(d.toordinal() - 1))[-14:]
    # c == o → doji
    rows = [_make_or_row(d_iso, "DOJI", o="50.00", h="51.00", lo="49.00", c="50.00")]
    for pd_day in prior_days:
        rows.append(_make_or_row(pd_day.isoformat(), "DOJI", volume=50000))
    _write_parquet(pd.DataFrame(rows), tmp_path / "opening5" / "2024.parquet")
    rows_2023 = [r for r in rows if r["date"].startswith("2023")]
    if rows_2023:
        _write_parquet(pd.DataFrame(rows_2023), tmp_path / "opening5" / "2023.parquet")

    from backtest.universe import build_candidates  # noqa: PLC0415
    candidates = build_candidates(d, _params())
    assert all(c.symbol != "DOJI" for c in candidates)


@needs_pyarrow
def test_allow_long_false_drops_long(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib  # noqa: PLC0415

    import backtest.cache  # noqa: PLC0415
    importlib.reload(backtest.cache)

    d = date(2024, 1, 10)
    d_iso = d.isoformat()

    pf = pd.DataFrame([_make_pf_row(d_iso, "AAPL")])
    _write_parquet(pf, tmp_path / "prefilter" / "2024.parquet")

    from backtest.calendar import trading_days  # noqa: PLC0415
    window_start = date.fromordinal(d.toordinal() - 30)
    prior_days = trading_days(window_start, date.fromordinal(d.toordinal() - 1))[-14:]
    rows = [_make_or_row(d_iso, "AAPL", o="50.00", c="50.80")]  # bullish → long
    for pd_day in prior_days:
        rows.append(_make_or_row(pd_day.isoformat(), "AAPL", volume=50000))
    _write_parquet(pd.DataFrame(rows), tmp_path / "opening5" / "2024.parquet")
    rows_2023 = [r for r in rows if r["date"].startswith("2023")]
    if rows_2023:
        _write_parquet(pd.DataFrame(rows_2023), tmp_path / "opening5" / "2023.parquet")

    from backtest.universe import build_candidates  # noqa: PLC0415
    candidates = build_candidates(d, _params(allow_long=False))
    assert all(c.symbol != "AAPL" for c in candidates)


@needs_pyarrow
def test_allow_short_false_drops_short(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib  # noqa: PLC0415

    import backtest.cache  # noqa: PLC0415
    importlib.reload(backtest.cache)

    d = date(2024, 1, 10)
    d_iso = d.isoformat()

    pf = pd.DataFrame([_make_pf_row(d_iso, "TSLA")])
    _write_parquet(pf, tmp_path / "prefilter" / "2024.parquet")

    from backtest.calendar import trading_days  # noqa: PLC0415
    window_start = date.fromordinal(d.toordinal() - 30)
    prior_days = trading_days(window_start, date.fromordinal(d.toordinal() - 1))[-14:]
    # bearish → short
    rows = [_make_or_row(d_iso, "TSLA", o="50.00", h="51.00", lo="48.00", c="49.00")]
    for pd_day in prior_days:
        rows.append(_make_or_row(pd_day.isoformat(), "TSLA", volume=50000))
    _write_parquet(pd.DataFrame(rows), tmp_path / "opening5" / "2024.parquet")
    rows_2023 = [r for r in rows if r["date"].startswith("2023")]
    if rows_2023:
        _write_parquet(pd.DataFrame(rows_2023), tmp_path / "opening5" / "2023.parquet")

    from backtest.universe import build_candidates  # noqa: PLC0415
    candidates = build_candidates(d, _params(allow_short=False))
    assert all(c.symbol != "TSLA" for c in candidates)


@needs_pyarrow
def test_ranking_deterministic_on_equal_rvol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tie-break: same rvol → symbols sorted alphabetically (asc)."""
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib  # noqa: PLC0415

    import backtest.cache  # noqa: PLC0415
    importlib.reload(backtest.cache)

    d = date(2024, 1, 10)
    d_iso = d.isoformat()

    pf = pd.DataFrame([
        _make_pf_row(d_iso, "ZZZ"),
        _make_pf_row(d_iso, "AAA"),
    ])
    _write_parquet(pf, tmp_path / "prefilter" / "2024.parquet")

    from backtest.calendar import trading_days  # noqa: PLC0415
    window_start = date.fromordinal(d.toordinal() - 30)
    prior_days = trading_days(window_start, date.fromordinal(d.toordinal() - 1))[-14:]

    rows = []
    for sym in ("ZZZ", "AAA"):
        rows.append(_make_or_row(d_iso, sym, volume=60000))
        for pd_day in prior_days:
            rows.append(_make_or_row(pd_day.isoformat(), sym, volume=60000))

    _write_parquet(pd.DataFrame(rows), tmp_path / "opening5" / "2024.parquet")
    rows_2023 = [r for r in rows if r["date"].startswith("2023")]
    if rows_2023:
        _write_parquet(pd.DataFrame(rows_2023), tmp_path / "opening5" / "2023.parquet")

    from backtest.universe import build_candidates  # noqa: PLC0415
    candidates = build_candidates(d, _params())
    syms = [c.symbol for c in candidates]
    # AAA should come before ZZZ (same rvol → alpha sort)
    assert syms.index("AAA") < syms.index("ZZZ")


@needs_pyarrow
def test_price_floor_uses_unadjusted_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A $2 stock that later reverse-split 1:10 shows a $20 adjusted open; the $5 floor
    must see the $2 it actually traded at. A name without raw data keeps adjusted."""
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib  # noqa: PLC0415

    import backtest.cache  # noqa: PLC0415
    importlib.reload(backtest.cache)

    d = date(2024, 1, 10)
    d_iso = d.isoformat()
    pf = pd.DataFrame([
        {**_make_pf_row(d_iso, "RSPLIT", prior_close=20.0), "prior_close_raw": "2.0"},
        {**_make_pf_row(d_iso, "NORMAL", prior_close=20.0), "prior_close_raw": ""},
    ])
    _write_parquet(pf, tmp_path / "prefilter" / "2024.parquet")

    from backtest.calendar import trading_days  # noqa: PLC0415
    window_start = date.fromordinal(d.toordinal() - 30)
    prior_days = trading_days(window_start, date.fromordinal(d.toordinal() - 1))[-14:]
    rows = []
    for sym in ("RSPLIT", "NORMAL"):
        rows.append(_make_or_row(d_iso, sym, volume=200000, o="20.00", h="21.00",
                                 lo="19.50", c="20.80"))
        for pd_day in prior_days:
            rows.append(_make_or_row(pd_day.isoformat(), sym, volume=50000))
    _write_parquet(pd.DataFrame([r for r in rows if r["date"].startswith("2024")]),
                   tmp_path / "opening5" / "2024.parquet")
    rows_2023 = [r for r in rows if r["date"].startswith("2023")]
    if rows_2023:
        _write_parquet(pd.DataFrame(rows_2023), tmp_path / "opening5" / "2023.parquet")

    from backtest.universe import build_candidates  # noqa: PLC0415
    syms = {c.symbol for c in build_candidates(d, _params())}
    assert "NORMAL" in syms
    assert "RSPLIT" not in syms


@needs_pyarrow
def test_live_ranking_keeps_bearish_and_range_filters_before_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """production_confirm_limit ranks like app/orb_or_collection._compute_ranked_candidates:
    bearish ORs keep their top-N slot (rejected later at entry), while is_range_valid
    failures and names without a tradable entry limit are dropped before ranking."""
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib  # noqa: PLC0415

    import backtest.cache  # noqa: PLC0415
    importlib.reload(backtest.cache)

    d = date(2024, 1, 10)
    d_iso = d.isoformat()
    syms = {
        # sym: (volume today, o, h, lo, c, atr)
        "BULL": (60000, "50.00", "51.00", "49.00", "50.80", 1.0),
        "BEAR": (90000, "50.00", "51.00", "49.00", "49.20", 1.0),
        "WIDE": (95000, "50.00", "53.50", "49.00", "53.00", 1.0),    # 4.5 > 3 x ATR
        "NARROW": (99000, "50.00", "50.02", "50.00", "50.01", 1.0),  # < 0.1 % of price
    }
    _write_parquet(pd.DataFrame([_make_pf_row(d_iso, s, atr=v[5]) for s, v in syms.items()]),
                   tmp_path / "prefilter" / "2024.parquet")
    from backtest.calendar import trading_days  # noqa: PLC0415
    prior = trading_days(date.fromordinal(d.toordinal() - 30),
                         date.fromordinal(d.toordinal() - 1))[-14:]
    rows = []
    for s, (vol, o, h, lo, c, _) in syms.items():
        rows.append(_make_or_row(d_iso, s, volume=vol, o=o, h=h, lo=lo, c=c))
        rows += [_make_or_row(p.isoformat(), s, volume=50000) for p in prior]
    _write_parquet(pd.DataFrame([r for r in rows if r["date"].startswith("2024")]),
                   tmp_path / "opening5" / "2024.parquet")
    _write_parquet(pd.DataFrame([r for r in rows if r["date"].startswith("2023")]),
                   tmp_path / "opening5" / "2023.parquet")

    from backtest.universe import build_candidates  # noqa: PLC0415
    live = _params(entry_mode="production_confirm_limit", range_filter=True, allow_short=False)
    got = build_candidates(d, live)
    assert [(c.symbol, c.is_bullish, c.side) for c in got] == [
        ("BEAR", False, "long"), ("BULL", True, "long"),
    ]
    assert [c.symbol for c in build_candidates(d, replace(live, top_n=1))] == ["BEAR"]
    # paper ranking unchanged: no range filter, bearish -> short
    paper = build_candidates(d, _params())
    assert {c.symbol: c.side for c in paper} == {
        "NARROW": "long", "WIDE": "long", "BEAR": "short", "BULL": "long",
    }


@needs_pyarrow
def test_etf_floor_real_rvol_and_flagged_only_when_appended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live (orb_scan._add_etf_floor_to_universe + _compute_ranked_candidates): SPY/QQQ are
    appended only when absent, exempt from the RVOL threshold, ranked by their REAL RVOL,
    flagged is_etf_floor only when appended, and need a full OR snapshot."""
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib  # noqa: PLC0415

    import backtest.cache  # noqa: PLC0415
    importlib.reload(backtest.cache)

    d = date(2024, 1, 10)
    d_iso = d.isoformat()
    syms = {
        # sym: today's OR volume (baseline 50000 -> rvol = vol / 50000), high, low
        "STK": (60000, "51.00", "49.00"),    # rvol 1.2, on merit
        "SPY": (100000, "51.00", "49.00"),   # rvol 2.0, on merit -> not a floor name
        "QQQ": (25000, "51.00", "49.00"),    # rvol 0.5, below threshold -> floor, real rvol
    }
    _write_parquet(pd.DataFrame([_make_pf_row(d_iso, s) for s in syms]),
                   tmp_path / "prefilter" / "2024.parquet")
    from backtest.calendar import trading_days  # noqa: PLC0415
    prior = trading_days(date.fromordinal(d.toordinal() - 30),
                         date.fromordinal(d.toordinal() - 1))[-14:]

    def write(today_high_low: dict[str, tuple[str, str]]) -> None:
        rows = []
        for s, (vol, _, _) in syms.items():
            h, lo = today_high_low[s]
            rows.append(_make_or_row(d_iso, s, volume=vol, h=h, lo=lo))
            rows += [_make_or_row(p.isoformat(), s, volume=50000) for p in prior]
        _write_parquet(pd.DataFrame([r for r in rows if r["date"].startswith("2024")]),
                       tmp_path / "opening5" / "2024.parquet")
        _write_parquet(pd.DataFrame([r for r in rows if r["date"].startswith("2023")]),
                       tmp_path / "opening5" / "2023.parquet")

    from backtest.universe import build_candidates  # noqa: PLC0415
    live = _params(entry_mode="production_confirm_limit", range_filter=True,
                   allow_short=False, include_etf_floor=True)

    write({s: (v[1], v[2]) for s, v in syms.items()})
    got = build_candidates(d, live)
    assert [(c.symbol, c.rvol, c.is_etf_floor, c.rvol_rank) for c in got] == [
        ("SPY", Decimal("2"), False, 1),
        ("STK", Decimal("1.2"), False, 2),
        ("QQQ", Decimal("0.5"), True, 3),
    ]

    # QQQ with a missing OR high (or low) has no OR snapshot: never appended
    for missing in (("", "49.00"), ("51.00", "")):
        write({**{s: (v[1], v[2]) for s, v in syms.items()}, "QQQ": missing})
        assert "QQQ" not in {c.symbol for c in build_candidates(d, live)}
