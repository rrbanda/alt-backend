"""ALT-SWING-01 signals: universe, trend template, rank and market regime. Pure.

All functions see only bars up to and including day D (the review day). The caller is
responsible for that slicing. ``tests/swing/test_signals.py`` proves that changing bars after
D changes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from app.swing import indicators as ind
from app.swing.rules import SwingRules


@dataclass(frozen=True)
class Bars:
    """One symbol's daily bars, oldest→newest, ending at day D. Prices are split-adjusted.

    ``raw_close`` is D's unadjusted close: the absolute price filter must not see future splits.
    """

    open: Sequence[float]
    high: Sequence[float]
    low: Sequence[float]
    close: Sequence[float]
    volume: Sequence[float]
    raw_close: float

    def __len__(self) -> int:
        return len(self.close)


@dataclass(frozen=True)
class Regime:
    """Market state on day D from SPY."""

    entries_allowed: bool
    force_exit: bool


def liquidity(bars: Bars, rules: SwingRules) -> float | None:
    """The 50-day average dollar volume if the symbol passes the price and liquidity filters."""
    if len(bars) < rules.min_bars or bars.raw_close < rules.min_price:
        return None
    adv = ind.avg_dollar_volume(bars.close, bars.volume, rules.adv_window)
    if adv is None or adv < rules.min_adv_usd:
        return None
    return adv


def select_universe(adv_by_symbol: Mapping[str, float], rules: SwingRules) -> frozenset[str]:
    """The ``universe_size`` most liquid eligible symbols (ties broken by symbol)."""
    eligible = [(adv, sym) for sym, adv in adv_by_symbol.items()
                if sym not in rules.excluded_symbols]
    eligible.sort(key=lambda t: (-t[0], t[1]))
    return frozenset(sym for _, sym in eligible[:rules.universe_size])


def passes_trend_template(bars: Bars, rules: SwingRules) -> bool:
    """Minervini-style trend template on day D (pre-registration rules)."""
    close = bars.close
    fast = ind.sma(close, rules.sma_fast)
    mid = ind.sma(close, rules.sma_mid)
    slow = ind.sma(close, rules.sma_slow)
    slow_then = ind.sma(close, rules.sma_slow, lag=rules.slow_rising_lag)
    high = ind.highest(bars.high, rules.high_window)
    if fast is None or mid is None or slow is None or slow_then is None or high is None:
        return False
    last = close[-1]
    return (last > fast > mid > slow
            and slow > slow_then
            and last >= rules.near_high_frac * high)


def rank_score(bars: Bars, rules: SwingRules) -> float | None:
    """Clenow regression score, or ``None`` if a daily move exceeded the gap limit."""
    move = ind.max_abs_move(bars.close, rules.rank_window - 1)
    if move is None or move > rules.max_daily_move:
        return None
    return ind.regression_score(bars.close, rules.rank_window)


def rank(scores: Mapping[str, float]) -> dict[str, int]:
    """Rank 1 = highest score; ties broken by symbol (Amendment 1)."""
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return {sym: i + 1 for i, (sym, _) in enumerate(ordered)}


def regime(spy_close: Sequence[float], rules: SwingRules) -> Regime:
    """Entries need SPY above its SMA200; below 0.97 × SMA200 everything exits."""
    base = ind.sma(spy_close, rules.regime_sma)
    if base is None:
        return Regime(entries_allowed=False, force_exit=False)
    last = spy_close[-1]
    return Regime(entries_allowed=last > base,
                  force_exit=last < rules.regime_exit_frac * base)


def split_blocked(sessions_until_split: int | None, rules: SwingRules) -> bool:
    """No entry when a split takes effect within the next ``split_block_sessions`` sessions."""
    if sessions_until_split is None:
        return False
    return 1 <= sessions_until_split <= rules.split_block_sessions
