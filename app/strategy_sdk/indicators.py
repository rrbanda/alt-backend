"""Price indicators for the Strategy SDK. Pure functions over oldest→newest sequences.

Every function returns ``None`` when there is not enough history, so callers can never act on
a half-formed indicator. Plain Python (no pandas/numpy): the paper image ships without them,
and the backtest must call exactly this code.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

TRADING_DAYS = 252


def sma(values: Sequence[float], n: int, lag: int = 0) -> float | None:
    """Mean of the ``n`` values ending ``lag`` bars before the last one."""
    end = len(values) - lag
    if n <= 0 or lag < 0 or end < n:
        return None
    return math.fsum(values[end - n:end]) / n


def highest(values: Sequence[float], n: int) -> float | None:
    """Maximum of the last ``n`` values."""
    if n <= 0 or len(values) < n:
        return None
    return max(values[-n:])


def true_ranges(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
                n: int) -> list[float] | None:
    """The last ``n`` true ranges (each needs the previous close)."""
    if n <= 0 or len(closes) < n + 1 or not len(highs) == len(lows) == len(closes):
        return None
    out = []
    for i in range(len(closes) - n, len(closes)):
        prev = closes[i - 1]
        out.append(max(highs[i] - lows[i], abs(highs[i] - prev), abs(lows[i] - prev)))
    return out


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
        n: int) -> float | None:
    """Average true range: simple mean of the last ``n`` true ranges (Amendment 1)."""
    tr = true_ranges(highs, lows, closes, n)
    return None if tr is None else math.fsum(tr) / n


def avg_dollar_volume(closes: Sequence[float], volumes: Sequence[float], n: int) -> float | None:
    """Mean of close × volume over the last ``n`` bars."""
    if n <= 0 or len(closes) < n or len(volumes) < n:
        return None
    return math.fsum(c * v for c, v in zip(closes[-n:], volumes[-n:], strict=True)) / n


def max_abs_move(closes: Sequence[float], n: int) -> float | None:
    """Largest |close/prev − 1| over the last ``n`` returns."""
    if n <= 0 or len(closes) < n + 1:
        return None
    window = closes[-(n + 1):]
    if min(window) <= 0:
        return None
    return max(abs(window[i] / window[i - 1] - 1.0) for i in range(1, len(window)))


def regression_score(closes: Sequence[float], n: int) -> float | None:
    """Clenow momentum: annualized exponential regression slope × R² over ``n`` closes.

    Fits ln(close) = a + b·t by ordinary least squares; returns (e^(252·b) − 1) · R².
    """
    if n < 3 or len(closes) < n:
        return None
    window = closes[-n:]
    if min(window) <= 0:
        return None
    ys = [math.log(c) for c in window]
    t_mean = (n - 1) / 2.0
    y_mean = math.fsum(ys) / n
    sxx = math.fsum((t - t_mean) ** 2 for t in range(n))
    sxy = math.fsum((t - t_mean) * (y - y_mean) for t, y in enumerate(ys))
    syy = math.fsum((y - y_mean) ** 2 for y in ys)
    slope = sxy / sxx
    r2 = 0.0 if syy == 0 else (sxy * sxy) / (sxx * syy)
    return (math.exp(slope * TRADING_DAYS) - 1.0) * r2
