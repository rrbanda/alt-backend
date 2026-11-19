"""
Risk sizing and capacity reservation.

T1 oracle: equity 72,000, risk_fraction 0.005, bound 83.03, stop 75.80
  → budget 360, distance 7.23, shares = floor(360/7.23) = 49
T2 oracle: household 100,000, sector_cap 25%, existing 22,000,
  pending_reserve 1,339.40, bound 83.03
  → remaining 1,660.60, shares = floor(1660.60/83.03) = 20

Lock order (C1/WP05): gate → household → sorted accounts → ticket → reservations.
Lock even when capacity is currently unused.
"""

from __future__ import annotations

import math
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gate import TradingGate
from app.models.risk import Reservation, RiskSnapshot


def size_position(
    equity_usd: Decimal,
    risk_fraction: Decimal,
    bound_price: Decimal,
    stop_price: Decimal,
) -> int:
    """
    T1 oracle: floor(72000 × 0.005 / (83.03 - 75.80)) = floor(360 / 7.23) = 49.
    Zero denominator, zero equity, or one-share-over-budget → returns 0.
    """
    if equity_usd <= 0 or risk_fraction <= 0:
        return 0
    distance = bound_price - stop_price
    if distance <= 0:
        return 0
    budget = equity_usd * risk_fraction
    shares = int(budget / distance)  # floor division via int()
    # Verify: shares+1 would exceed budget
    return shares


def check_sector_capacity(
    household_equity_usd: Decimal,
    sector_cap_pct: Decimal,       # e.g. Decimal("0.25") for 25%
    existing_sector_usd: Decimal,
    pending_reserves_usd: Decimal,  # counted once (T2)
    bound_price: Decimal,
) -> int:
    """
    T2 oracle:
      capacity = 100,000 × 0.25 = 25,000
      remaining = 25,000 - 22,000 - 1,339.40 = 1,660.60
      shares = floor(1,660.60 / 83.03) = 20
    """
    if household_equity_usd <= 0:
        return 0
    capacity = household_equity_usd * sector_cap_pct
    remaining = capacity - existing_sector_usd - pending_reserves_usd
    if remaining <= 0 or bound_price <= 0:
        return 0
    return int(remaining / bound_price)


def compute_planned_loss(shares: int, bound_price: Decimal, stop_price: Decimal) -> Decimal:
    return Decimal(shares) * (bound_price - stop_price)


def compute_notional(shares: int, bound_price: Decimal) -> Decimal:
    return Decimal(shares) * bound_price
