"""ALT-SWING-01 entries, stops and exits. Pure.

Fill rules (pre-registration):
- The entry is a limit-on-open at close_D × 1.02. It fills at the open if open ≤ limit.
- The stop is the fill − 2 × ATR20_D. It is never lowered, and is raised to the fill once a
  close reaches fill + 3 × ATR20_D, effective the next session.
- On each bar, open ≤ stop exits at the open; otherwise low ≤ stop exits at the stop.
- Review exits fill at the next open.
"""

from __future__ import annotations

from enum import StrEnum

from app.swing import indicators as ind
from app.swing.rules import SwingRules
from app.swing.signals import Bars


class ExitReason(StrEnum):
    STOP = "stop"
    TRAIL = "trail_sma"
    RANK = "rank"
    TEMPLATE = "template"
    REGIME = "regime"
    DELISTED = "delisted"


def entry_limit(close: float, rules: SwingRules) -> float:
    return close * rules.entry_limit_frac


def entry_fill(open_price: float, limit: float) -> float | None:
    """The limit-on-open fill price, or ``None`` if the open is above the limit."""
    return open_price if 0 < open_price <= limit else None


def initial_stop(fill: float, atr: float, rules: SwingRules) -> float:
    return fill - rules.stop_atr * atr


def raised_stop(stop: float, fill: float, atr: float, close: float, rules: SwingRules) -> float:
    """The stop for the next session: raised to the fill once close ≥ fill + 3 × ATR."""
    if close >= fill + rules.breakeven_atr * atr:
        return max(stop, fill)
    return stop


def stop_fill(open_price: float, low: float, stop: float) -> float | None:
    """The stop's fill on a bar, or ``None`` if the bar doesn't reach it (open first)."""
    if open_price <= stop:
        return open_price
    if low <= stop:
        return stop
    return None


def review_exit(bars: Bars, symbol_rank: int | None, template_now: bool, template_prev: bool,
                rules: SwingRules) -> ExitReason | None:
    """The weekly-review exit for a held stock on day D, checked in a fixed order."""
    trail = ind.sma(bars.close, rules.trail_sma)
    if trail is not None and bars.close[-1] < trail:
        return ExitReason.TRAIL
    if symbol_rank is None or symbol_rank > rules.exit_rank:
        return ExitReason.RANK
    if not template_now and not template_prev:
        return ExitReason.TEMPLATE
    return None
