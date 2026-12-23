"""ALT-SWING-01 position sizing: fixed fractional risk, drawdown throttle, caps. Pure, Decimal."""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal

from app.swing.rules import SwingRules


def risk_fraction(equity: Decimal, peak: Decimal, rules: SwingRules) -> Decimal:
    """0.75% of equity, halved while equity is more than 8% below its peak."""
    if peak > 0 and equity < peak * (Decimal(1) - rules.throttle_drawdown):
        return rules.throttle_risk_frac
    return rules.risk_frac


def _floor(x: Decimal) -> int:
    return int(x.to_integral_value(rounding=ROUND_FLOOR))


def planned_shares(equity: Decimal, peak: Decimal, atr: float, close: float, cash: Decimal,
                   rules: SwingRules) -> int:
    """Shares to order on day D, or 0 if not even one share fits.

    risk shares = floor(equity × risk / (stop_atr × ATR)). Capped so the position at the
    limit price (close × entry_limit_frac) is at most ``max_position_frac`` of equity and fits
    the available cash.
    """
    if equity <= 0 or atr <= 0 or close <= 0 or cash <= 0:
        return 0
    per_share_risk = Decimal(repr(rules.stop_atr * atr))
    limit = Decimal(repr(close * rules.entry_limit_frac))
    by_risk = _floor(equity * risk_fraction(equity, peak, rules) / per_share_risk)
    by_cap = _floor(equity * rules.max_position_frac / limit)
    by_cash = _floor(cash / limit)
    return max(0, min(by_risk, by_cap, by_cash))


def affordable_shares(planned: int, fill: Decimal, cash: Decimal, cost_frac: Decimal) -> int:
    """Shares actually bought at the fill: ``planned``, cut to what the cash covers."""
    if planned <= 0 or fill <= 0 or cash <= 0:
        return 0
    per_share = fill * (Decimal(1) + cost_frac)
    return max(0, min(planned, _floor(cash / per_share)))
