"""Arm metrics posted in runner-result (contract v1 / v1.3).

Lives outside experiment_runner.py so it is part of the engine import closure
(backtest/engine_digest.py ENTRY_POINTS): the numbers alt-agi evaluates are computed by
code covered by ``engine_digest``, and a pinned replication computes them with the
primary's code.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from backtest.metrics import compute_metrics

PROFIT_FACTOR_CAP = 1000.0


def _finite(x: float, cap: float | None = None) -> float:
    if math.isnan(x):
        return 0.0
    if math.isinf(x):
        return (cap if cap is not None else 0.0) * (1 if x > 0 else -1)
    return float(x)


def segment_metrics(day_results: list[Any], start: date | None = None,
                    end: date | None = None) -> dict[str, float | int]:
    """Contract metric block M for the days in [start, end] (ISO-date inclusive).

    Equity metrics start from the segment's first-day equity, so in-sample and
    out-of-sample are each measured as their own run of the same equity curve.
    """
    lo = start.isoformat() if start else ""
    hi = end.isoformat() if end else "9999"
    days = [dr for dr in day_results if lo <= str(dr.date)[:10] <= hi]
    rs: list[float] = [r for dr in days for r in _trade_rs(dr)]
    n = len(rs)
    mean_r = sum(rs) / n if n else 0.0
    std_r = math.sqrt(sum((r - mean_r) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    if not days:
        m = None
    else:
        m = compute_metrics(days, Decimal(str(days[0].equity_start)))
    return {
        "n_trades": n,
        "mean_r": _finite(mean_r),
        "std_r": _finite(std_r),
        "hit_ratio": _finite(m.hit_ratio) if m else 0.0,
        "expectancy_r": _finite(m.expectancy_r) if m else 0.0,
        "profit_factor": _finite(m.profit_factor, PROFIT_FACTOR_CAP) if m and n else 0.0,
        "sharpe": _finite(m.sharpe) if m else 0.0,
        "max_drawdown": _finite(m.max_drawdown) if m else 0.0,
        "total_return": _finite(m.total_return) if m else 0.0,
    }


def _trade_rs(day: Any) -> list[float]:
    rs: list[float] = []
    for t in day.trades:
        try:
            rs.append(float(t.r_multiple))
        except (TypeError, ValueError):
            pass
    return rs


def daily_series(day_results: list[Any], start: date, end: date,
                 is_trading_day: Callable[[date], bool]) -> list[dict[str, Any]]:
    """[{date, sum_r, n}] for EVERY trading day in [start, end] (contract v1.3).

    Days the engine did not report (no candidates / no data) are zero-trade days, so
    both arms of a claim always carry the identical date list. Uses the same R values
    as ``segment_metrics`` (sum of n == n_trades, sum of sum_r == n_trades * mean_r).
    """
    by_date: dict[str, list[float]] = {}
    for dr in day_results:
        key = str(dr.date)[:10]
        if start.isoformat() <= key <= end.isoformat():
            by_date.setdefault(key, []).extend(_trade_rs(dr))
    out: list[dict[str, Any]] = []
    d = start
    while d <= end:
        if is_trading_day(d):
            rs = by_date.pop(d.isoformat(), [])
            out.append({"date": d.isoformat(), "sum_r": _finite(math.fsum(rs)), "n": len(rs)})
        d += timedelta(days=1)
    stray = sorted(k for k, rs in by_date.items() if rs)
    if stray:
        raise ValueError(f"engine reported trades on non-trading days {stray[:5]}")
    return out


def arm_metrics(day_results: list[Any], claim: Any,
                is_trading_day: Callable[[date], bool] | None = None,
                ) -> dict[str, dict[str, Any]]:
    """Per-segment metric blocks M (+ ``daily`` when a trading-day calendar is given).

    ``claim`` needs ``start``, ``end``, ``in_sample_end`` and ``oos_start`` dates."""
    segs = {"full": (claim.start, claim.end),
            "in_sample": (claim.start, claim.in_sample_end),
            "out_of_sample": (claim.oos_start, claim.end)}
    out: dict[str, dict[str, Any]] = {}
    for name, (lo, hi) in segs.items():
        block: dict[str, Any] = dict(segment_metrics(day_results, lo, hi))
        if is_trading_day is not None:
            block["daily"] = daily_series(day_results, lo, hi, is_trading_day)
        out[name] = block
    return out
