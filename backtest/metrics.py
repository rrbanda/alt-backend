"""Performance statistics from a trade log.

Spec §10. All stats use daily returns. Sharpe uses rf=0 (documented).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass
class Metrics:
    trades: int
    trades_per_day: float
    hit_ratio: float
    avg_win_r: float
    avg_loss_r: float
    expectancy_r: float
    profit_factor: float
    total_return: float
    cagr: float
    ann_volatility: float
    sharpe: float              # rf = 0
    sortino: float
    max_drawdown: float        # fraction (negative)
    max_dd_duration_days: int
    worst_day: float
    best_day: float
    pct_days_traded: float
    long_trades: int
    short_trades: int
    total_commission: Decimal
    total_fees: Decimal
    total_slippage: Decimal
    by_year: dict[int, dict[str, Any]] = field(default_factory=dict)


def _daily_returns(day_results: list[Any]) -> list[float]:
    """Per-session fractional return (0.0 when the session started at non-positive equity)."""
    daily_returns: list[float] = []
    for dr in day_results:
        eq_start = float(dr.equity_start)
        eq_end = float(dr.equity_end)
        if eq_start > 0:
            ret = (eq_end - eq_start) / eq_start
        else:
            ret = 0.0
        daily_returns.append(ret)
    return daily_returns


def _trade_stats(all_trades: list[Any]) -> tuple[float, float, float, float, float]:
    """(hit_ratio, avg_win_r, avg_loss_r, expectancy_r, profit_factor) over the trade log."""
    n_trades = len(all_trades)
    r_multiples = []
    for t in all_trades:
        try:
            r_multiples.append(float(t.r_multiple))
        except (ValueError, AttributeError):
            pass

    wins = [r for r in r_multiples if r > 0]
    losses = [r for r in r_multiples if r <= 0]
    hit_ratio = len(wins) / n_trades if n_trades > 0 else 0.0
    avg_win_r = sum(wins) / len(wins) if wins else 0.0
    avg_loss_r = sum(losses) / len(losses) if losses else 0.0
    expectancy_r = sum(r_multiples) / n_trades if n_trades > 0 else 0.0

    win_pnl = sum(float(t.net_pnl) for t in all_trades if float(t.r_multiple) > 0)
    loss_pnl = abs(sum(float(t.net_pnl) for t in all_trades if float(t.r_multiple) <= 0))
    profit_factor = win_pnl / loss_pnl if loss_pnl > 0 else float("inf")
    return hit_ratio, avg_win_r, avg_loss_r, expectancy_r, profit_factor


def _return_and_cagr(
    day_results: list[Any], initial_equity: Decimal, total_days: int
) -> tuple[float, float]:
    """(total_return, cagr) from initial equity to the last session's closing equity."""
    equity = float(initial_equity)
    final_equity = equity
    for dr in day_results:
        final_equity = float(dr.equity_end)

    total_return = (final_equity - equity) / equity if equity > 0 else 0.0

    n_years = total_days / 252.0
    if n_years > 0 and equity > 0:
        cagr = (final_equity / equity) ** (1.0 / n_years) - 1.0
    else:
        cagr = 0.0
    return total_return, cagr


def _vol_sharpe_sortino(daily_returns: list[float]) -> tuple[float, float, float]:
    """(ann_volatility, sharpe, sortino), rf = 0."""
    if len(daily_returns) > 1:
        mean_r = sum(daily_returns) / len(daily_returns)
        variance = sum((r - mean_r) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
        daily_vol = math.sqrt(variance)
        ann_vol = daily_vol * math.sqrt(252)
        sharpe = (mean_r * 252) / (ann_vol) if ann_vol > 0 else 0.0
    else:
        ann_vol = 0.0
        sharpe = 0.0

    downside = [r for r in daily_returns if r < 0]
    if downside:
        ds_variance = sum(r ** 2 for r in downside) / len(downside)
        ds_vol = math.sqrt(ds_variance) * math.sqrt(252)
        mean_annual = (sum(daily_returns) / len(daily_returns)) * 252
        sortino = mean_annual / ds_vol if ds_vol > 0 else 0.0
    else:
        sortino = float("inf")
    return ann_vol, sharpe, sortino


def _max_drawdown(day_results: list[Any], initial_equity: Decimal) -> tuple[float, int]:
    """(max_drawdown fraction (<= 0), max drawdown duration in sessions)."""
    peak = float(initial_equity)
    max_dd = 0.0
    dd_start: int | None = None
    max_dd_duration = 0
    current_dd_start: int | None = None
    running_equity = float(initial_equity)
    for i, dr in enumerate(day_results):
        running_equity = float(dr.equity_end)
        if running_equity > peak:
            peak = running_equity
            current_dd_start = None
        elif peak > 0:
            dd = (running_equity - peak) / peak
            if dd < max_dd:
                max_dd = dd
                dd_start = current_dd_start if current_dd_start is not None else i
            if current_dd_start is None:
                current_dd_start = i
            if dd_start is not None:
                max_dd_duration = max(max_dd_duration, i - dd_start)
    return max_dd, max_dd_duration


def _by_year(
    day_results: list[Any], daily_returns: list[float]
) -> dict[int, dict[str, Any]]:
    """Per-calendar-year trades / return / sharpe breakdown."""
    by_year: dict[int, dict[str, Any]] = {}
    year_trades: dict[int, list] = {}  # type: ignore[type-arg]
    year_returns: dict[int, list[float]] = {}
    for dr, ret in zip(day_results, daily_returns, strict=False):
        yr = int(dr.date[:4])
        year_trades.setdefault(yr, []).extend(dr.trades)
        year_returns.setdefault(yr, []).append(ret)

    for yr, yr_rets in year_returns.items():
        yr_trades = year_trades.get(yr, [])
        yr_mean = sum(yr_rets) / len(yr_rets) if yr_rets else 0.0
        yr_vol = 0.0
        if len(yr_rets) > 1:
            var = sum((r - yr_mean) ** 2 for r in yr_rets) / (len(yr_rets) - 1)
            yr_vol = math.sqrt(var) * math.sqrt(252)
        yr_sharpe = (yr_mean * 252) / yr_vol if yr_vol > 0 else 0.0
        yr_total_return = (1.0 + yr_mean) ** len(yr_rets) - 1.0
        by_year[yr] = {
            "trades": len(yr_trades),
            "return": yr_total_return,
            "sharpe": yr_sharpe,
        }
    return by_year


def compute_metrics(
    day_results: list[Any],  # list[DayResult]
    initial_equity: Decimal,
) -> Metrics:
    """Compute all metrics from day results."""
    if not day_results:
        return _empty_metrics()

    total_days = len(day_results)
    all_trades = [t for dr in day_results for t in dr.trades]
    n_trades = len(all_trades)

    daily_returns = _daily_returns(day_results)
    hit_ratio, avg_win_r, avg_loss_r, expectancy_r, profit_factor = _trade_stats(all_trades)
    total_return, cagr = _return_and_cagr(day_results, initial_equity, total_days)
    ann_vol, sharpe, sortino = _vol_sharpe_sortino(daily_returns)
    max_dd, max_dd_duration = _max_drawdown(day_results, initial_equity)
    by_year = _by_year(day_results, daily_returns)

    worst_day = min(daily_returns) if daily_returns else 0.0
    best_day = max(daily_returns) if daily_returns else 0.0

    days_traded = sum(1 for dr in day_results if dr.trades)
    pct_days_traded = days_traded / total_days if total_days > 0 else 0.0

    long_trades = sum(1 for t in all_trades if t.side == "long")
    short_trades = sum(1 for t in all_trades if t.side == "short")

    total_commission = sum(
        (Decimal(t.commission) for t in all_trades), Decimal("0")
    )
    total_fees = sum(
        (Decimal(t.fees) for t in all_trades), Decimal("0")
    )
    total_slippage = sum(
        (Decimal(t.slippage_cost) for t in all_trades), Decimal("0")
    )

    return Metrics(
        trades=n_trades,
        trades_per_day=n_trades / total_days if total_days > 0 else 0.0,
        hit_ratio=hit_ratio,
        avg_win_r=avg_win_r,
        avg_loss_r=avg_loss_r,
        expectancy_r=expectancy_r,
        profit_factor=profit_factor,
        total_return=total_return,
        cagr=cagr,
        ann_volatility=ann_vol,
        sharpe=sharpe,
        sortino=sortino,
        max_drawdown=max_dd,
        max_dd_duration_days=max_dd_duration,
        worst_day=worst_day,
        best_day=best_day,
        pct_days_traded=pct_days_traded,
        long_trades=long_trades,
        short_trades=short_trades,
        total_commission=total_commission,
        total_fees=total_fees,
        total_slippage=total_slippage,
        by_year=by_year,
    )


def _empty_metrics() -> Metrics:
    return Metrics(
        trades=0, trades_per_day=0.0, hit_ratio=0.0, avg_win_r=0.0,
        avg_loss_r=0.0, expectancy_r=0.0, profit_factor=0.0,
        total_return=0.0, cagr=0.0, ann_volatility=0.0, sharpe=0.0,
        sortino=0.0, max_drawdown=0.0, max_dd_duration_days=0,
        worst_day=0.0, best_day=0.0, pct_days_traded=0.0,
        long_trades=0, short_trades=0,
        total_commission=Decimal("0"), total_fees=Decimal("0"),
        total_slippage=Decimal("0"), by_year={},
    )
