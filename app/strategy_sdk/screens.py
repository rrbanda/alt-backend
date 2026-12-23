"""Reusable, tested screens: liquidity, universe, trend template, momentum rank, regime. Pure.

Strategies compose these, and generated code must use them rather than re-deriving them
(ADR-010). Every function sees only the bars it is given.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from app.strategy_sdk import indicators as ind
from app.strategy_sdk.core import Bars


def avg_dollar_volume_if_liquid(bars: Bars, *, min_bars: int, min_price: float, window: int,
                                min_adv_usd: float) -> float | None:
    """The ``window``-day average dollar volume, if the price and liquidity floors pass."""
    if len(bars) < min_bars or bars.raw_close < min_price:
        return None
    adv = ind.avg_dollar_volume(bars.close, bars.volume, window)
    if adv is None or adv < min_adv_usd:
        return None
    return adv


def top_by_value(values: Mapping[str, float], n: int,
                 excluded: Iterable[str] = ()) -> frozenset[str]:
    """The ``n`` largest values (ties broken by symbol), without ``excluded`` symbols."""
    skip = set(excluded)
    eligible = sorted(((v, s) for s, v in values.items() if s not in skip),
                      key=lambda t: (-t[0], t[1]))
    return frozenset(s for _, s in eligible[:n])


def trend_template(bars: Bars, *, fast: int = 50, mid: int = 150, slow: int = 200,
                   slow_rising_lag: int = 20, high_window: int = 252,
                   near_high_frac: float = 0.75) -> bool:
    """Minervini-style stage-2 uptrend: close > SMAfast > SMAmid > SMAslow, SMAslow rising,
    and close within ``1 − near_high_frac`` of the ``high_window`` high."""
    close = bars.close
    f = ind.sma(close, fast)
    m = ind.sma(close, mid)
    s = ind.sma(close, slow)
    s_then = ind.sma(close, slow, lag=slow_rising_lag)
    high = ind.highest(bars.high, high_window)
    if f is None or m is None or s is None or s_then is None or high is None:
        return False
    last = close[-1]
    return last > f > m > s and s > s_then and last >= near_high_frac * high


def momentum_score(bars: Bars, *, window: int = 90, max_daily_move: float = 0.15) -> float | None:
    """Clenow regression score over ``window`` closes; None if any daily move > the limit."""
    move = ind.max_abs_move(bars.close, window - 1)
    if move is None or move > max_daily_move:
        return None
    return ind.regression_score(bars.close, window)


def rank(scores: Mapping[str, float]) -> dict[str, int]:
    """Rank 1 = highest score; ties broken by symbol."""
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return {sym: i + 1 for i, (sym, _) in enumerate(ordered)}


@dataclass(frozen=True)
class Regime:
    entries_allowed: bool
    force_exit: bool


def sma_regime(closes: Sequence[float], *, sma: int = 200, exit_frac: float = 0.97) -> Regime:
    """Entries need close > SMA; below ``exit_frac`` × SMA everything should exit."""
    base = ind.sma(closes, sma)
    if base is None:
        return Regime(entries_allowed=False, force_exit=False)
    last = closes[-1]
    return Regime(entries_allowed=last > base, force_exit=last < exit_frac * base)


def above_sma(closes: Sequence[float], n: int) -> bool:
    """Last close strictly above its ``n``-day SMA. Raises with fewer than ``n`` closes."""
    base = ind.sma(closes, n)
    if base is None:
        raise ValueError(f"{len(closes)} closes, need {n}")
    return closes[-1] > base


def split_blocked(sessions_until_split: int | None, block_sessions: int) -> bool:
    """A split takes effect within the next ``block_sessions`` sessions."""
    if sessions_until_split is None:
        return False
    return 1 <= sessions_until_split <= block_sessions
