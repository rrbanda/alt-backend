"""
WP05 risk oracle tests — pure functions only.

T1: equity 72,000, risk_fraction 0.005, bound 83.03, stop 75.80 → 49 shares
T2: household 100,000, sector_cap 25%, existing 22,000, pending 1,339.40,
    bound 83.03 → 20 shares
T3: concurrent claims on T2 capacity must not exceed 20 shares total.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.risk_service import (
    check_sector_capacity,
    compute_notional,
    compute_planned_loss,
    size_position,
)


def test_t1_oracle_49_shares():
    """T1: floor(72000 × 0.005 / (83.03 - 75.80)) = floor(360 / 7.23) = 49."""
    shares = size_position(
        equity_usd=Decimal("72000"),
        risk_fraction=Decimal("0.005"),
        bound_price=Decimal("83.03"),
        stop_price=Decimal("75.80"),
    )
    assert shares == 49, f"Expected 49, got {shares}"


def test_t1_fifty_shares_exceeds_budget():
    """50 shares would cost 50 × 7.23 = 361.50 > 360 budget → rejected."""
    shares = size_position(
        equity_usd=Decimal("72000"),
        risk_fraction=Decimal("0.005"),
        bound_price=Decimal("83.03"),
        stop_price=Decimal("75.80"),
    )
    # Verify: 50 shares would exceed budget
    budget = Decimal("72000") * Decimal("0.005")
    distance = Decimal("83.03") - Decimal("75.80")
    cost_50 = 50 * distance
    assert cost_50 > budget, "50 shares must exceed budget"
    assert shares == 49


def test_t1_planned_loss():
    """T1 planned loss: 49 × 7.23 = 354.27"""
    loss = compute_planned_loss(49, Decimal("83.03"), Decimal("75.80"))
    assert abs(loss - Decimal("354.27")) < Decimal("0.01"), f"loss={loss}"


def test_t1_notional():
    """T1 notional: 49 × 83.03 = 4,068.47"""
    notional = compute_notional(49, Decimal("83.03"))
    assert abs(notional - Decimal("4068.47")) < Decimal("0.01"), f"notional={notional}"


def test_t2_oracle_20_shares():
    """
    T2: household 100,000 × 25% = 25,000 capacity.
    existing 22,000 + pending 1,339.40 = 23,339.40 used.
    remaining 1,660.60 / 83.03 = floor(20.0) = 20 shares.
    """
    shares = check_sector_capacity(
        household_equity_usd=Decimal("100000"),
        sector_cap_pct=Decimal("0.25"),
        existing_sector_usd=Decimal("22000"),
        pending_reserves_usd=Decimal("1339.40"),
        bound_price=Decimal("83.03"),
    )
    assert shares == 20, f"Expected 20, got {shares}"


def test_t2_pending_reserve_counted_once():
    """The pending reserve is counted once — not doubled (T2)."""
    shares_with_reserve = check_sector_capacity(
        household_equity_usd=Decimal("100000"),
        sector_cap_pct=Decimal("0.25"),
        existing_sector_usd=Decimal("22000"),
        pending_reserves_usd=Decimal("1339.40"),
        bound_price=Decimal("83.03"),
    )
    # If counted twice: remaining = 25000 - 22000 - 2678.80 = 321.20 → 3 shares
    # Correct (once): remaining = 25000 - 22000 - 1339.40 = 1660.60 → 20 shares
    assert shares_with_reserve == 20


def test_zero_denominator_returns_zero():
    """Zero equity denominator → 0, not CLEAR."""
    shares = size_position(Decimal("0"), Decimal("0.005"), Decimal("83.03"), Decimal("75.80"))
    assert shares == 0


def test_zero_household_equity_blocked():
    """Zero household equity → 0 (blocked)."""
    shares = check_sector_capacity(
        household_equity_usd=Decimal("0"),
        sector_cap_pct=Decimal("0.25"),
        existing_sector_usd=Decimal("0"),
        pending_reserves_usd=Decimal("0"),
        bound_price=Decimal("83.03"),
    )
    assert shares == 0


def test_risk_fraction_exact_round_trip():
    """0.005 must survive arithmetic without floating-point distortion (BT3)."""
    fraction = Decimal("0.005")
    equity = Decimal("72000")
    budget = equity * fraction
    assert str(budget) == "360.000", f"budget={budget}"
