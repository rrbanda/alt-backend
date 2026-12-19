"""Tests for backtest/engine.py.

Uses a synthetic 3-day dataset with known expected trades.
Tests determinism by running twice and comparing CSV output.
"""
from __future__ import annotations

import importlib.util
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from backtest.config import CostModel, RunConfig, StrategyParams

_pyarrow_available = importlib.util.find_spec("pyarrow") is not None
needs_pyarrow = pytest.mark.skipif(
    not _pyarrow_available,
    reason="pyarrow not installed — run: pip install -e '.[backtest]'",
)


def _params(**kwargs: object) -> StrategyParams:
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
        entry_mode="stop_at_or",
        eod_exit_min_before_close=0,
        entry_cutoff_min_before_close=0,
        profit_target_r=None,
        breakeven_at_r=None,
        dead_zone=None,
        stop_atr_fraction=Decimal("0.10"),
        stop_mode="atr_fraction",
        feed="sip",
        confirm_seconds=60,
        entry_ttl_seconds=60,
        retest_ttl_seconds=600,
        rs_filter=False,
        rs_tolerance=Decimal("0.005"),
        range_filter=False,
        include_etf_floor=False,
        exclude_etfs=False,
        universe_mode="full",
        daily_loss_limit_usd=None,
        min_quantity=1,
        macro_blackout=False,
        bear_regime_reduction=False,
    )
    defaults.update(kwargs)
    return StrategyParams(**defaults)  # type: ignore[arg-type]


def _costs_zero() -> CostModel:
    return CostModel(
        commission_per_share=Decimal("0"),
        commission_min_per_order=Decimal("0"),
        sec_fee_rate=Decimal("0"),
        taf_per_share_sold=Decimal("0"),
        taf_max_per_trade=Decimal("0"),
        slippage_ticks_entry=0,
        slippage_ticks_exit=0,
        slippage_bps_extra=Decimal("0"),
    )


def _write_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False, engine="pyarrow")


def _make_minute_bar(
    ts_utc: str, sym: str, o: str, h: str, lo: str, c: str, vol: int = 10000
) -> dict:  # type: ignore[type-arg]
    return {
        "ts": ts_utc, "symbol": sym, "open": o, "high": h,
        "low": lo, "close": c, "volume": vol, "trade_count": 100, "vwap": o,
    }


def _or5_row(
    d_iso: str, sym: str, volume: int = 50000,
    o: str = "100.00", h: str = "101.00", lo: str = "99.00", c: str = "101.00",
) -> dict:  # type: ignore[type-arg]
    return {"date": d_iso, "symbol": sym, "open": o, "high": h,
            "low": lo, "close": c, "volume": volume}


def _pf_row(d_iso: str, sym: str, atr: str = "2.00") -> dict:  # type: ignore[type-arg]
    return {"date": d_iso, "symbol": sym, "atr14": atr,
            "adv14": "5000000", "prior_close": "100.00"}


@needs_pyarrow
def test_engine_3day_synthetic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3-day synthetic dataset:
    Day 1 (2024-01-02): AAPL long, hits EOD exit at close (eod_exit_min=0)
    Day 2 (2024-01-03): TSLA long, stopped out
    Day 3 (2024-01-04): no candidates (no prefilter data)

    Zero costs for exact P&L computation.
    """
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib  # noqa: PLC0415

    import backtest.cache  # noqa: PLC0415
    importlib.reload(backtest.cache)

    from backtest.calendar import trading_days  # noqa: PLC0415

    d1 = date(2024, 1, 2)
    d2 = date(2024, 1, 3)
    d3 = date(2024, 1, 4)

    # Prefilter: AAPL on d1, TSLA on d2 only
    pf_rows = [
        _pf_row(d1.isoformat(), "AAPL"),
        _pf_row(d2.isoformat(), "TSLA"),
    ]
    _write_parquet(pd.DataFrame(pf_rows), tmp_path / "prefilter" / "2024.parquet")

    # Build 14-session RVOL baselines
    window_start = date.fromordinal(d1.toordinal() - 30)
    prior_d1 = trading_days(window_start, date.fromordinal(d1.toordinal() - 1))[-14:]
    prior_d2 = trading_days(window_start, date.fromordinal(d2.toordinal() - 1))[-14:]

    # Opening5: bullish candles for both
    or5 = [
        _or5_row(d1.isoformat(), "AAPL", o="100.00", h="101.00", lo="99.00", c="101.00"),
        _or5_row(d2.isoformat(), "TSLA", o="200.00", h="201.00", lo="199.00", c="200.80"),
    ]
    for pd_day in prior_d1:
        or5.append(_or5_row(pd_day.isoformat(), "AAPL"))
    for pd_day in prior_d2:
        or5.append(
            _or5_row(pd_day.isoformat(), "TSLA",
                     o="200.00", h="201.00", lo="199.00", c="200.50")
        )

    or5_df = pd.DataFrame(or5)
    _write_parquet(
        or5_df[or5_df["date"].str.startswith("2024")],
        tmp_path / "opening5" / "2024.parquet",
    )
    rows_2023 = or5_df[or5_df["date"].str.startswith("2023")]
    if not rows_2023.empty:
        _write_parquet(rows_2023, tmp_path / "opening5" / "2023.parquet")

    # Day 1 minute bars: AAPL enters at 09:35 ET (14:35 UTC in winter)
    # or_high=101.00, atr=2.0 → stop=101.00-0.20=100.80
    # Entry bar: high=101.05 → triggers at max(101.00, 101.00)=101.00
    # Last bar close=102.00 → EOD exit
    min_d1 = [
        _make_minute_bar(
            "2024-01-02T14:35:00+00:00", "AAPL",
            "101.00", "101.05", "100.90", "101.02",
        ),
        _make_minute_bar(
            "2024-01-02T14:36:00+00:00", "AAPL",
            "101.02", "101.20", "100.95", "101.10",
        ),
        _make_minute_bar(
            "2024-01-02T20:59:00+00:00", "AAPL",
            "102.00", "102.10", "101.80", "102.00",
        ),
    ]
    _write_parquet(
        pd.DataFrame(min_d1),
        tmp_path / "minute" / "2024" / f"{d1.isoformat()}.parquet",
    )

    # Day 2 minute bars: TSLA enters, then stop hit
    # or_high=201.00, atr=2.0 → stop=201.00-0.20=200.80
    # Entry bar: high=201.05 → triggers at 201.00
    # Next bar: low=200.70 <= 200.80 → stop hit
    min_d2 = [
        _make_minute_bar(
            "2024-01-03T14:35:00+00:00", "TSLA",
            "201.00", "201.05", "200.90", "201.02",
        ),
        _make_minute_bar(
            "2024-01-03T14:36:00+00:00", "TSLA",
            "200.70", "200.80", "200.60", "200.75",
        ),
    ]
    _write_parquet(
        pd.DataFrame(min_d2),
        tmp_path / "minute" / "2024" / f"{d2.isoformat()}.parquet",
    )

    # Day 3: no prefilter entry and no minute data → no candidates, no trades
    _write_parquet(
        pd.DataFrame([], columns=[
            "ts", "symbol", "open", "high", "low", "close",
            "volume", "trade_count", "vwap",
        ]),
        tmp_path / "minute" / "2024" / f"{d3.isoformat()}.parquet",
    )

    cfg = RunConfig(
        name="test_3day",
        start=d1,
        end=d3,
        initial_equity=Decimal("100000"),
        compounding=True,
        params=_params(),
        costs=_costs_zero(),
    )

    output_dir = tmp_path / "runs" / "test_3day"
    from backtest.engine import run_backtest  # noqa: PLC0415
    results = run_backtest(cfg, output_dir)

    # 3 day results
    assert len(results) == 3

    # Day 1: AAPL long, EOD exit
    day1 = results[0]
    assert day1.date == d1.isoformat()
    assert len(day1.trades) == 1
    assert day1.trades[0].symbol == "AAPL"
    assert day1.trades[0].side == "long"
    assert day1.trades[0].exit_reason == "EOD"

    # Day 2: TSLA long, stopped
    day2 = results[1]
    assert day2.date == d2.isoformat()
    assert len(day2.trades) == 1
    assert day2.trades[0].symbol == "TSLA"
    assert day2.trades[0].exit_reason == "STOP"

    # Day 3: no trades
    day3 = results[2]
    assert day3.date == d3.isoformat()
    assert len(day3.trades) == 0

    # Determinism: run again and compare
    output_dir2 = tmp_path / "runs" / "test_3day_v2"
    results2 = run_backtest(cfg, output_dir2)

    assert len(results) == len(results2)
    for dr1, dr2 in zip(results, results2, strict=True):
        assert len(dr1.trades) == len(dr2.trades)
        for t1, t2 in zip(dr1.trades, dr2.trades, strict=True):
            assert t1.entry_price == t2.entry_price
            assert t1.exit_price == t2.exit_price
            assert t1.exit_reason == t2.exit_reason
            assert t1.qty == t2.qty


def test_mark_index_matches_linear_scan() -> None:
    """engine.build_mark_index/mark_at (bisect) == the former per-call linear scan,
    for sorted, shuffled and duplicate-timestamp bars, at every probe time."""
    import random
    from datetime import UTC, datetime, timedelta

    from backtest.engine import build_mark_index, mark_at
    from backtest.live_entry import parse_ts

    def linear(bars: list[dict], t: datetime, fallback: Decimal) -> Decimal:  # type: ignore[type-arg]
        last = fallback
        for b in bars:
            if parse_ts(b["ts"]) + timedelta(minutes=1) <= t:
                last = Decimal(str(b["close"]))
            else:
                break
        return last

    rng = random.Random(7)
    t0 = datetime(2024, 1, 10, 14, 30, tzinfo=UTC)
    sorted_bars = [{"ts": (t0 + timedelta(minutes=i)).isoformat(),
                    "close": f"{50 + rng.random():.2f}"} for i in range(60)]
    shuffled = sorted_bars[:]
    rng.shuffle(shuffled)
    dupes = sorted_bars[:10] + sorted_bars[5:15] + sorted_bars[30:]
    fb = Decimal("49.5")
    probes = [t0 + timedelta(seconds=30 * k) for k in range(-4, 130)]
    for bars in (sorted_bars, shuffled, dupes, []):
        idx = build_mark_index(bars)
        for t in probes:
            assert mark_at(idx, t, fb) == linear(bars, t, fb)
    assert mark_at(None, t0, fb) == fb


def test_compounding_off_sizes_every_session_at_initial_equity(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """compounding=False (experiment runner: pinned live equity): each session's sizing
    equity is initial_equity; the reported equity path still accumulates P&L."""
    import dataclasses as dc  # noqa: PLC0415

    import backtest.engine as eng  # noqa: PLC0415
    from backtest.config import production  # noqa: PLC0415
    seen: list[Decimal] = []

    def fake_day(**kw: Any) -> Any:
        from backtest.live_entry import DayCounters  # noqa: PLC0415
        seen.append(kw["equity_start"])
        tr = eng.TradeRecord(**{f: "" for f in eng._TRADE_FIELDS
                               if f not in ("rvol_rank", "or_volume", "qty",
                                            "same_bar_ambiguity", "entry_ambiguity")},
                             rvol_rank=1, or_volume=1, qty=1, same_bar_ambiguity=False)
        tr.net_pnl = "100"
        tr.entry_time = "2022-01-03T14:40:00+00:00"
        return [tr], DayCounters(), 0

    monkeypatch.setattr(eng, "_run_day_production", fake_day)
    monkeypatch.setattr(eng, "_load_minute_bars", lambda d: [{"symbol": "X"}])
    cand = lambda d, p: [object()]  # noqa: E731
    base = production(start=date(2022, 1, 3), end=date(2022, 1, 5))
    base = dc.replace(base, params=dc.replace(base.params, macro_blackout=False,
                                              bear_regime_reduction=False,
                                              vix_stress_reduction=False, rs_filter=False))
    for compounding, expected in ((True, ["100000", "100100", "100200"]),
                                  (False, ["90000", "90000", "90000"])):
        seen.clear()
        cfg = dc.replace(base, compounding=compounding,
                         initial_equity=Decimal("100000" if compounding else "90000"))
        days = eng.run_backtest(cfg, tmp_path / str(compounding), candidate_fn=cand)
        assert [str(x) for x in seen] == expected
        assert days[-1].equity_end == cfg.initial_equity + 300


# ── realised R multiple ───────────────────────────────────────────────────────


def test_realized_r_multiple_uses_actual_fill_and_stop():
    from decimal import Decimal as D

    from backtest.engine import realized_r_multiple

    # filled 26.86, stop 26.00, 100 sh → $86 risk; +$86 net is +1R (not the +14R a
    # 0.06 planned rshare would report)
    assert realized_r_multiple(D("86"), D("26.86"), D("26.00"), 100) == 1.0
    assert realized_r_multiple(D("-43"), D("26.86"), D("26.00"), 100) == -0.5
    # short side: risk is |entry - stop|
    assert realized_r_multiple(D("50"), D("10.00"), D("10.50"), 100) == 1.0


def test_realized_r_multiple_degenerate_inputs_are_zero():
    from decimal import Decimal as D

    from backtest.engine import realized_r_multiple

    assert realized_r_multiple(D("10"), D("5"), D("5"), 100) == 0.0
    assert realized_r_multiple(D("10"), D("5"), D("4"), 0) == 0.0


def test_production_preset_models_alpaca_zero_commission():
    from decimal import Decimal as D

    from backtest.config import paper, production

    prod = production()
    assert prod.costs.commission_per_share == D("0")
    assert prod.costs.commission_min_per_order == D("0")
    assert prod.costs.sec_fee_rate > 0  # regulatory fees still charged
    assert paper().costs.commission_per_share == D("0.0035")  # paper replication unchanged


def test_atr_fraction_stop_is_on_the_losing_side_and_uses_fraction():
    from decimal import Decimal as D

    from backtest.engine import atr_fraction_stop

    assert atr_fraction_stop(D("100"), D("2"), "long", D("0.10")) == D("99.80")
    assert atr_fraction_stop(D("100"), D("2"), "short", D("0.10")) == D("100.20")
    assert atr_fraction_stop(D("100"), D("2"), "long", D("0.25")) == D("99.50")
    # short rounds up to a valid tick (never tighter than the fraction)
    assert atr_fraction_stop(D("100"), D("1.234"), "short", D("0.10")) == D("100.13")


# ── paper path: time-ordered entries ──────────────────────────────────────────


def _paper_cand(sym: str, rank: int) -> Any:
    from types import SimpleNamespace  # noqa: PLC0415

    return SimpleNamespace(symbol=sym, side="long", rvol=Decimal("5"), rvol_rank=rank,
                           atr14=Decimal("2"), or_open=Decimal("99.5"),
                           or_high=Decimal("100"), or_low=Decimal("99"), or_volume=10**7)


def _paper_day(cands: list[Any], bars: list[dict], **params: object) -> Any:  # type: ignore[type-arg]
    import backtest.engine as eng  # noqa: PLC0415

    cfg = RunConfig(name="t", start=date(2022, 3, 2), end=date(2022, 3, 2),
                    params=_params(stop_mode="or_low", allow_short=False, **params),
                    costs=_costs_zero())
    day = eng.DayResult(date="2022-03-02", equity_start=Decimal("100000"))
    rejected: list[tuple[str, str]] = []
    eng._run_day_paper(
        config=cfg, d=date(2022, 3, 2), candidates=cands, all_bars=bars,
        size_eq=Decimal("100000"), equity=Decimal("100000"), bear_regime=False,
        day_result=day, reject=lambda s, t, r: rejected.append((s, r)),
        write_trade=lambda t: None,
    )
    return day, rejected


def _breakout_then(sym: str, entry_min: int, stop_min: int | None) -> list[dict]:  # type: ignore[type-arg]
    """Breaks 100 at 09:{entry_min} ET; trades down through the 99 stop at stop_min."""
    def ts(m: int) -> str:
        return f"2022-03-02T{14 + (30 + m) // 60:02d}:{(30 + m) % 60:02d}:00Z"
    bars = [_make_minute_bar(ts(entry_min), sym, "99.90", "100.20", "99.90", "100.10")]
    if stop_min is not None:
        bars.append(_make_minute_bar(ts(stop_min), sym, "99.50", "99.50", "98.50", "98.60"))
    else:
        bars.append(_make_minute_bar(ts(entry_min + 30), sym, "101", "101.5", "100.9", "101.2"))
    return bars


def test_paper_loss_limit_only_sees_losses_already_realised() -> None:
    """A (rank 1) stops out at 09:50. B (rank 2) entered at 09:40, before that loss, so it
    trades; C entered at 10:00, after it, so the $1 loss limit blocks C. The old rank-order
    loop blocked B on a loss that had not happened yet."""
    bars = (_breakout_then("AAAA", 6, 20) + _breakout_then("BBBB", 10, None)
            + _breakout_then("CCCC", 30, None))
    day, rejected = _paper_day(
        [_paper_cand("AAAA", 1), _paper_cand("BBBB", 2), _paper_cand("CCCC", 3)], bars,
        daily_loss_limit_usd=Decimal("1"),
    )
    assert [t.symbol for t in day.trades] == ["AAAA", "BBBB"]
    assert ("CCCC", "DAILY_LOSS_LIMIT") in rejected


def test_paper_portfolio_risk_cap_binds_on_overlapping_positions() -> None:
    """Two overlapping positions at 1% risk each against a 1.5% portfolio cap: the
    second is cut to the remaining 0.5%. Rank-order simulation released the first
    position's risk before sizing the second, so the cap never bound."""
    bars = _breakout_then("AAAA", 6, None) + _breakout_then("BBBB", 10, None)
    day, _ = _paper_day([_paper_cand("AAAA", 1), _paper_cand("BBBB", 2)], bars,
                        max_portfolio_risk=Decimal("0.015"))
    qty = {t.symbol: t.qty for t in day.trades}
    assert qty["AAAA"] == 1000  # $1,000 risk / $1 per share
    assert qty["BBBB"] == 500   # only $500 of portfolio risk left
