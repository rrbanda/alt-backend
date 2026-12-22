"""D2 balanced trend: the decision rule, as a pure function.

Rule (alt-data PR-2026-12-21-goal-portfolios.md, adopted by the owner 2026-12-21):
60% S&P 500 and 40% 7-10y Treasuries; each sleeve is held only while its signal ETF closes
above its 200-day simple moving average, otherwise that sleeve sits in T-bills (BIL).
Decided on the second-to-last trading day's close of the month, traded at the last close.

Live differences from the backtest, by design:
- the S&P sleeve is held as IVV (same index as SPY) because ALT-ORB-01 trades SPY in the same
  account; the signal still uses SPY's closes, exactly as tested.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

STRATEGY_ID = "d2-balanced-trend"
SMA_DAYS = 200
CASH = "BIL"
# (signal symbol, held symbol, weight)
SLEEVES: tuple[tuple[str, str, float], ...] = (("SPY", "IVV", 0.6), ("IEF", "IEF", 0.4))
SIGNAL_SYMBOLS = tuple(s for s, _, _ in SLEEVES)
HELD_SYMBOLS = tuple(sorted({h for _, h, _ in SLEEVES} | {CASH}))


def decide(
    closes: Mapping[str, Sequence[float]],
) -> tuple[dict[str, float], dict[str, dict[str, float]]]:
    """Target weights by held symbol, plus the signal detail for the audit record.

    ``closes`` holds each signal symbol's daily closes, oldest first, ending at the decision
    close. Raises ValueError with fewer than SMA_DAYS closes (never guess a trend).
    """
    weights: dict[str, float] = {}
    detail: dict[str, dict[str, float]] = {}
    for sig, held, w in SLEEVES:
        series = [float(x) for x in closes.get(sig, [])]
        if len(series) < SMA_DAYS:
            raise ValueError(f"{sig}: {len(series)} closes, need {SMA_DAYS}")
        last = series[-1]
        sma = sum(series[-SMA_DAYS:]) / SMA_DAYS
        up = last > sma
        target = held if up else CASH
        weights[target] = weights.get(target, 0.0) + w
        detail[sig] = {"close": last, "sma200": sma, "in_uptrend": float(up)}
    return weights, detail
