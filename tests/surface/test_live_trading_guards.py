"""Tests for live trading safety guards — PDT, position size, circuit breaker, etc.

All guards are pure functions — no DB, no Alpaca, no mocks needed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.services.live_trading_guards import (
    check_circuit_breaker,
    check_market_hours,
    check_min_order_value,
    check_pdt_compliance,
    check_position_size,
    run_all_live_guards,
)


def _et(hour: int, minute: int = 0) -> datetime:
    """Create an ET datetime for testing (UTC-5, no DST for simplicity)."""
    import pytz
    et = pytz.timezone("America/New_York")
    return datetime(2026, 12, 4, hour, minute, tzinfo=et)


# ---------------------------------------------------------------------------
# PDT compliance
# ---------------------------------------------------------------------------

def test_pdt_above_25k_always_passes():
    result = check_pdt_compliance(equity=Decimal("25001"), daytrades_last_5_days=10)
    assert result is None


def test_pdt_exactly_25k_passes():
    result = check_pdt_compliance(equity=Decimal("25000"), daytrades_last_5_days=10)
    assert result is None


def test_pdt_below_25k_under_limit_passes():
    result = check_pdt_compliance(equity=Decimal("20000"), daytrades_last_5_days=2)
    assert result is None


def test_pdt_below_25k_at_limit_blocked():
    result = check_pdt_compliance(equity=Decimal("20000"), daytrades_last_5_days=3)
    assert result is not None
    assert "PDT_VIOLATION" in result
    assert "3" in result


def test_pdt_below_25k_over_limit_blocked():
    result = check_pdt_compliance(equity=Decimal("15000"), daytrades_last_5_days=5)
    assert result is not None
    assert "PDT_VIOLATION" in result


# ---------------------------------------------------------------------------
# Position size
# ---------------------------------------------------------------------------

def test_position_size_within_live_limit():
    # 5% of $100,000 = $5,000
    result = check_position_size(Decimal("4999"), Decimal("100000"), is_live=True)
    assert result is None


def test_position_size_exceeds_live_limit():
    # 5% of $100,000 = $5,000; $5,001 exceeds
    result = check_position_size(Decimal("5001"), Decimal("100000"), is_live=True)
    assert result is not None
    assert "POSITION_TOO_LARGE" in result


def test_position_size_within_paper_limit():
    # 10% of $100,000 = $10,000
    result = check_position_size(Decimal("9999"), Decimal("100000"), is_live=False)
    assert result is None


def test_position_size_exceeds_paper_limit():
    result = check_position_size(Decimal("10001"), Decimal("100000"), is_live=False)
    assert result is not None
    assert "POSITION_TOO_LARGE" in result


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------

def test_circuit_breaker_no_losses_passes():
    result = check_circuit_breaker(0, Decimal("0"), Decimal("100000"))
    assert result is None


def test_circuit_breaker_two_losses_passes():
    result = check_circuit_breaker(2, Decimal("-200"), Decimal("100000"))
    assert result is None


def test_circuit_breaker_three_consecutive_blocked():
    result = check_circuit_breaker(3, Decimal("-300"), Decimal("100000"))
    assert result is not None
    assert "CIRCUIT_BREAKER" in result
    assert "consecutive" in result


def test_circuit_breaker_session_loss_pct_blocked():
    # 2% of $100,000 = $2,000 loss threshold
    result = check_circuit_breaker(1, Decimal("-2000"), Decimal("100000"))
    assert result is not None
    assert "CIRCUIT_BREAKER" in result


def test_circuit_breaker_session_loss_just_under_passes():
    result = check_circuit_breaker(1, Decimal("-1999"), Decimal("100000"))
    assert result is None


def test_circuit_breaker_positive_pnl_always_passes():
    result = check_circuit_breaker(0, Decimal("+500"), Decimal("100000"))
    assert result is None


# ---------------------------------------------------------------------------
# Market hours
# ---------------------------------------------------------------------------

def test_market_hours_during_session_passes():
    assert check_market_hours(_et(10, 30)) is None
    assert check_market_hours(_et(9, 30)) is None
    assert check_market_hours(_et(15, 59)) is None


def test_market_hours_premarket_blocked():
    result = check_market_hours(_et(9, 29))
    assert result is not None
    assert "pre-market" in result


def test_market_hours_after_close_blocked():
    result = check_market_hours(_et(16, 0))
    assert result is not None
    assert "after-hours" in result


def test_market_hours_midnight_blocked():
    result = check_market_hours(_et(0, 0))
    assert result is not None


# ---------------------------------------------------------------------------
# Min order value
# ---------------------------------------------------------------------------

def test_min_order_value_passes():
    assert check_min_order_value(Decimal("500")) is None
    assert check_min_order_value(Decimal("10000")) is None


def test_min_order_value_too_small_blocked():
    result = check_min_order_value(Decimal("499"))
    assert result is not None
    assert "ORDER_TOO_SMALL" in result


# ---------------------------------------------------------------------------
# Composite guard
# ---------------------------------------------------------------------------

def test_composite_guard_all_pass():
    result = run_all_live_guards(
        equity=Decimal("100000"),
        planned_notional=Decimal("3000"),
        planned_risk=Decimal("150"),
        daytrades_last_5_days=1,
        consecutive_losses=0,
        session_realized_pnl=Decimal("0"),
        now_et=_et(10, 30),
    )
    assert result is None


def test_composite_guard_pdt_fires():
    result = run_all_live_guards(
        equity=Decimal("20000"),        # below $25K
        planned_notional=Decimal("3000"),
        planned_risk=Decimal("150"),
        daytrades_last_5_days=3,         # at PDT limit
        consecutive_losses=0,
        session_realized_pnl=Decimal("0"),
        now_et=_et(10, 30),
    )
    assert result is not None
    assert "PDT_VIOLATION" in result


def test_composite_guard_market_hours_fires_first():
    """Market hours check fires before PDT — ordering matters."""
    result = run_all_live_guards(
        equity=Decimal("20000"),
        planned_notional=Decimal("3000"),
        planned_risk=Decimal("150"),
        daytrades_last_5_days=5,
        consecutive_losses=5,
        session_realized_pnl=Decimal("-5000"),
        now_et=_et(8, 0),               # pre-market
    )
    assert result is not None
    assert "OUTSIDE_MARKET_HOURS" in result


def test_composite_guard_circuit_breaker_fires():
    result = run_all_live_guards(
        equity=Decimal("100000"),
        planned_notional=Decimal("3000"),
        planned_risk=Decimal("150"),
        daytrades_last_5_days=0,
        consecutive_losses=3,
        session_realized_pnl=Decimal("-300"),
        now_et=_et(11, 0),
    )
    assert result is not None
    assert "CIRCUIT_BREAKER" in result
