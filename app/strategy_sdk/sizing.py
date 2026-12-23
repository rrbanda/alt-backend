"""Position sizing helpers: fixed fractional risk, drawdown throttle, equity cap. Pure, Decimal."""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal


def floor_int(x: Decimal) -> int:
    return int(x.to_integral_value(rounding=ROUND_FLOOR))


def dec(x: float) -> Decimal:
    """Exact Decimal of a Python or numpy float (numpy 2's repr is ``np.float64(...)``)."""
    return Decimal(repr(float(x)))


def throttled_risk(equity: Decimal, peak: Decimal, *, risk: Decimal, throttled: Decimal,
                   drawdown: Decimal) -> Decimal:
    """``risk``, or ``throttled`` while equity is more than ``drawdown`` below its peak."""
    if peak > 0 and equity < peak * (Decimal(1) - drawdown):
        return throttled
    return risk


def risk_shares(equity: Decimal, risk_frac: Decimal, per_share_risk: float, *,
                max_position_frac: Decimal, ref_price: float) -> int:
    """floor(equity × risk / per-share risk), capped so shares × ``ref_price`` ≤ the equity cap."""
    if equity <= 0 or per_share_risk <= 0 or ref_price <= 0:
        return 0
    by_risk = floor_int(equity * risk_frac / dec(per_share_risk))
    by_cap = floor_int(equity * max_position_frac / dec(ref_price))
    return max(0, min(by_risk, by_cap))


def affordable(shares: int, price: Decimal, cash: Decimal, cost_frac: Decimal) -> int:
    """``shares``, cut to what ``cash`` covers at ``price`` plus costs."""
    if shares <= 0 or price <= 0 or cash <= 0:
        return 0
    return max(0, min(shares, floor_int(cash / (price * (Decimal(1) + cost_frac)))))
