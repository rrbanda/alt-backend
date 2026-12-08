"""Tests for backtest/metrics.py.

All expected values are hand-computed from the daily return series.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from backtest.metrics import compute_metrics


@dataclass
class _FakeTrade:
    side: str = "long"
    r_multiple: str = "1.0"
    net_pnl: str = "100"
    commission: str = "0.35"
    fees: str = "0.10"
    slippage_cost: str = "0.50"
    exit_reason: str = "STOP"
    binding_constraint: str = "q_trade"
    same_bar_ambiguity: bool = False


@dataclass
class _FakeDayResult:
    date: str
    trades: list[Any] = field(default_factory=list)
    rejections: list[Any] = field(default_factory=list)
    equity_start: Decimal = Decimal("100000")
    equity_end: Decimal = Decimal("100000")


def test_sharpe_on_known_series() -> None:
    """Sharpe on a simple 2-day series with known returns."""
    # Day 1: equity 100000 → 101000 (return = 0.01)
    # Day 2: equity 101000 → 100000 (return = -1000/101000 ≈ -0.0099)
    dr1 = _FakeDayResult("2024-01-02", equity_start=Decimal("100000"), equity_end=Decimal("101000"))
    dr2 = _FakeDayResult("2024-01-03", equity_start=Decimal("101000"), equity_end=Decimal("100000"))
    dr1.trades = [_FakeTrade(r_multiple="1.0", net_pnl="1000")]
    dr2.trades = [_FakeTrade(r_multiple="-1.0", net_pnl="-1010")]

    m = compute_metrics([dr1, dr2], Decimal("100000"))

    # Daily returns
    r1 = 1000 / 100000  # 0.01
    r2 = -1000 / 101000  # ≈ -0.00990099
    mean_r = (r1 + r2) / 2
    # sample variance
    var = ((r1 - mean_r) ** 2 + (r2 - mean_r) ** 2) / 1
    daily_vol = math.sqrt(var)
    ann_vol = daily_vol * math.sqrt(252)
    expected_sharpe = (mean_r * 252) / ann_vol if ann_vol > 0 else 0.0

    assert abs(m.sharpe - expected_sharpe) < 0.01
    assert m.trades == 2
    assert m.hit_ratio == 0.5


def test_max_drawdown_on_known_equity_curve() -> None:
    """Max drawdown on a known equity curve.

    Equity: 100000 → 110000 → 90000 → 95000
    Peak at 110000, trough at 90000 → DD = (90000-110000)/110000 ≈ -18.18%
    """
    days = [
        _FakeDayResult("2024-01-02", equity_start=Decimal("100000"), equity_end=Decimal("110000")),
        _FakeDayResult("2024-01-03", equity_start=Decimal("110000"), equity_end=Decimal("90000")),
        _FakeDayResult("2024-01-04", equity_start=Decimal("90000"), equity_end=Decimal("95000")),
    ]
    for dr in days:
        dr.trades = []

    m = compute_metrics(days, Decimal("100000"))
    expected_dd = (90000 - 110000) / 110000  # ≈ -0.1818
    assert abs(m.max_drawdown - expected_dd) < 0.001


def test_cagr_on_two_year_series() -> None:
    """CAGR on a simple 2-year series (504 trading days)."""
    # 100000 → 150000 over 504 days (≈ 2 years at 252 days/year)
    n_days = 504
    daily_return_pct = 150000 / 100000  # total factor
    daily_step = daily_return_pct ** (1 / n_days)  # geometric step per day

    days = []
    eq = Decimal("100000")
    for i in range(n_days):
        d_str = f"2022-{(i // 21 + 1):02d}-{(i % 21 + 1):02d}"
        new_eq = eq * Decimal(str(daily_step))
        dr = _FakeDayResult(date=d_str, equity_start=eq, equity_end=new_eq)
        dr.trades = []
        days.append(dr)
        eq = new_eq

    m = compute_metrics(days, Decimal("100000"))
    # Expected CAGR: (150000/100000)^(1/2) - 1 = sqrt(1.5) - 1 ≈ 0.2247
    expected_cagr = math.sqrt(1.5) - 1
    assert abs(m.cagr - expected_cagr) < 0.01


def test_total_return() -> None:
    days = [
        _FakeDayResult("2024-01-02", equity_start=Decimal("100000"), equity_end=Decimal("120000")),
    ]
    days[0].trades = []
    m = compute_metrics(days, Decimal("100000"))
    assert abs(m.total_return - 0.20) < 1e-9


def test_empty_day_results() -> None:
    m = compute_metrics([], Decimal("100000"))
    assert m.trades == 0
    assert m.sharpe == 0.0
    assert m.total_return == 0.0


def test_hit_ratio_and_expectancy() -> None:
    """2 wins (R=2.0), 2 losses (R=-1.0) → hit_ratio=0.5, expectancy=0.5."""
    trades = [
        _FakeTrade(r_multiple="2.0", net_pnl="200"),
        _FakeTrade(r_multiple="2.0", net_pnl="200"),
        _FakeTrade(r_multiple="-1.0", net_pnl="-100"),
        _FakeTrade(r_multiple="-1.0", net_pnl="-100"),
    ]
    dr = _FakeDayResult(
        "2024-01-02", trades=trades,
        equity_start=Decimal("100000"), equity_end=Decimal("100200"),
    )
    m = compute_metrics([dr], Decimal("100000"))
    assert m.hit_ratio == 0.5
    assert abs(m.expectancy_r - 0.5) < 1e-9
    assert m.long_trades == 4


def test_by_year_breakdown() -> None:
    days = [
        _FakeDayResult("2022-06-01", equity_start=Decimal("100000"), equity_end=Decimal("101000")),
        _FakeDayResult("2023-06-01", equity_start=Decimal("101000"), equity_end=Decimal("102000")),
    ]
    for dr in days:
        dr.trades = []
    m = compute_metrics(days, Decimal("100000"))
    assert 2022 in m.by_year
    assert 2023 in m.by_year
