"""Live trading safety guards — PDT check, risk limits, circuit breaker.

These guards MUST pass before any live (non-paper) order is submitted.
They are intentionally separate from the paper trading path so the same
strategy code can run in both modes with mode-appropriate safety levels.

All guards fail-closed: any exception → block the trade and log.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# PDT (Pattern Day Trader) Rule
# ---------------------------------------------------------------------------
# FINRA Rule 4210: Accounts with < $25,000 equity may not execute more than
# 3 round-trip day trades within any 5 rolling business days.
# A "round trip" is opening + closing the same position in the same day.
# PDT violation → account flagged, trading restricted.
_PDT_MAX_DAYTRADES = 3
_PDT_WINDOW_DAYS = 5
_PDT_MIN_EQUITY_USD = Decimal("25000")


def check_pdt_compliance(
    equity: Decimal,
    daytrades_last_5_days: int,
) -> str | None:
    """Return rejection reason if the trade would violate PDT rules, else None.

    Args:
        equity: Current account equity in USD.
        daytrades_last_5_days: Number of round-trip day trades in past 5 business days.

    Returns:
        Rejection reason string if blocked, None if allowed.
    """
    if equity >= _PDT_MIN_EQUITY_USD:
        return None  # Above $25K — PDT rule doesn't apply

    if daytrades_last_5_days >= _PDT_MAX_DAYTRADES:
        return (
            f"PDT_VIOLATION: {daytrades_last_5_days} day trades in past 5 days "
            f"(max {_PDT_MAX_DAYTRADES} for accounts < ${_PDT_MIN_EQUITY_USD:,}). "
            f"Equity=${equity:.2f}. Raise equity above $25,000 to lift restriction."
        )
    return None


# ---------------------------------------------------------------------------
# Max Position Size
# ---------------------------------------------------------------------------
# Hard cap on single position notional value to limit catastrophic loss.
# Paper: 10% of equity (lenient — it's simulated)
# Live: 5% of equity (tighter — real money)
_MAX_POSITION_PCT_LIVE = Decimal("0.05")
_MAX_POSITION_PCT_PAPER = Decimal("0.10")


def check_position_size(
    planned_notional: Decimal,
    equity: Decimal,
    is_live: bool = False,
) -> str | None:
    """Return rejection reason if position is too large relative to equity."""
    limit_pct = _MAX_POSITION_PCT_LIVE if is_live else _MAX_POSITION_PCT_PAPER
    max_notional = equity * limit_pct
    if planned_notional > max_notional:
        return (
            f"POSITION_TOO_LARGE: notional=${planned_notional:.2f} exceeds "
            f"{limit_pct * 100:.0f}% of equity (${max_notional:.2f}). "
            f"Reduce position size."
        )
    return None


# ---------------------------------------------------------------------------
# Circuit Breaker — Consecutive Losses
# ---------------------------------------------------------------------------
# After N consecutive losing trades, halt new entries for the rest of the session.
# Prevents runaway losses during adverse market conditions.
_CIRCUIT_BREAKER_CONSECUTIVE_LOSSES = 3
_CIRCUIT_BREAKER_SESSION_LOSS_PCT = Decimal("0.02")  # 2% of equity


def check_circuit_breaker(
    consecutive_losses: int,
    session_realized_pnl: Decimal,
    equity: Decimal,
) -> str | None:
    """Return rejection reason if circuit breaker is triggered.

    LIVE-only: called from run_all_live_guards(), which ORB runs only when
    TRADING_MODE is LIVE (permanently disabled), so it has no paper effect.
    `consecutive_losses` is the current losing streak (ORB passes
    session_stats["consecutive_losses"]: +1 per losing close, reset to 0 by a
    winning close), not the session's total number of losses.
    """
    if consecutive_losses >= _CIRCUIT_BREAKER_CONSECUTIVE_LOSSES:
        return (
            f"CIRCUIT_BREAKER: {consecutive_losses} consecutive losing trades. "
            f"Halting new entries for remainder of session. "
            f"Session P&L: ${session_realized_pnl:.2f}."
        )
    session_loss_pct = abs(session_realized_pnl) / equity if equity > 0 else Decimal("0")
    if session_realized_pnl < 0 and session_loss_pct >= _CIRCUIT_BREAKER_SESSION_LOSS_PCT:
        return (
            f"CIRCUIT_BREAKER: Session loss ${abs(session_realized_pnl):.2f} "
            f"({session_loss_pct * 100:.1f}%) exceeds {_CIRCUIT_BREAKER_SESSION_LOSS_PCT * 100:.0f}% limit. "  # noqa: E501
            f"Halting new entries."
        )
    return None


# ---------------------------------------------------------------------------
# Minimum Order Value (avoid penny/micro trades that inflate commission cost)
# ---------------------------------------------------------------------------
_MIN_ORDER_NOTIONAL_USD = Decimal("500")


def check_min_order_value(planned_notional: Decimal) -> str | None:
    """Return rejection reason if order notional is below minimum."""
    if planned_notional < _MIN_ORDER_NOTIONAL_USD:
        return (
            f"ORDER_TOO_SMALL: notional=${planned_notional:.2f} below "
            f"minimum ${_MIN_ORDER_NOTIONAL_USD}. "
            f"Increase position size or raise entry limit."
        )
    return None


# ---------------------------------------------------------------------------
# Market Hours Guard
# ---------------------------------------------------------------------------


def check_market_hours(now_et: datetime) -> str | None:
    """Return rejection reason if outside regular market hours."""
    hour, minute = now_et.hour, now_et.minute
    # Regular market hours: 9:30 AM – 4:00 PM ET
    if (hour, minute) < (9, 30):
        return f"OUTSIDE_MARKET_HOURS: pre-market ({hour:02d}:{minute:02d} ET). No live orders before 09:30."  # noqa: E501
    if (hour, minute) >= (16, 0):
        return f"OUTSIDE_MARKET_HOURS: after-hours ({hour:02d}:{minute:02d} ET). No live orders after 16:00."  # noqa: E501
    return None


# ---------------------------------------------------------------------------
# Composite live-order guard
# ---------------------------------------------------------------------------


def run_all_live_guards(
    equity: Decimal,
    planned_notional: Decimal,
    planned_risk: Decimal,
    daytrades_last_5_days: int,
    consecutive_losses: int,
    session_realized_pnl: Decimal,
    now_et: datetime,
) -> str | None:
    """Run all live trading guards in sequence. Return first rejection reason or None.

    Args:
        equity: Current account equity USD.
        planned_notional: Entry price × quantity USD.
        planned_risk: Stop distance × quantity USD.
        daytrades_last_5_days: PDT day trade count (rolling 5 business days).
        consecutive_losses: Consecutive losing trades this session.
        session_realized_pnl: Net realized P&L this session USD (negative = loss).
        now_et: Current ET datetime for market hours check.

    Returns:
        None if all guards pass, rejection reason string if any guard fires.
    """
    if equity <= 0:
        return "ZERO_EQUITY_GUARD: Account equity is zero or negative — trading halted"

    checks: list[tuple[Callable[..., str | None], tuple[Any, ...]]] = [
        (check_market_hours, (now_et,)),
        (check_pdt_compliance, (equity, daytrades_last_5_days)),
        (check_position_size, (planned_notional, equity, True)),
        (check_min_order_value, (planned_notional,)),
        (check_circuit_breaker, (consecutive_losses, session_realized_pnl, equity)),
    ]
    for check_fn, args in checks:
        reason = check_fn(*args)
        if reason:
            logger.warning(
                "live_guard_blocked reason=%s equity=%.2f notional=%.2f",
                reason[:80],
                float(equity),
                float(planned_notional),
            )
            return reason
    return None
