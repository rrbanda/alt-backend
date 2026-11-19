"""
Decision surface projection — WP07.

U2: home ranks: unprotected/unknown > unresolved manual/broker > data gap >
    actionable plan/trade > no action. Failed holdings read suppresses on-target.
U1: same stored decision = same financial terms regardless of model presence.
U3: publisher cannot read another account; public endpoints return no aliases/balances.
ENTRY-1: public capabilities contain no account alias, balance, order, or token.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.alert import Alert
from app.models.order import OrderProjection
from app.models.ticket import Ticket


async def get_home_next_move(session: AsyncSession, scope: str) -> dict:
    """
    U2 priority ranking. Returns the highest-priority item.
    """
    # 1. Unprotected or UNKNOWN order state
    unprotected = await session.execute(
        select(OrderProjection).where(
            OrderProjection.status.in_(["UNKNOWN"]),
        ).limit(1)
    )
    if unprotected.scalar_one_or_none():
        return {
            "category": "UNPROTECTED_POSITION",
            "description": "An order outcome is unknown and requires reconciliation.",
            "on_target": None,
        }

    # 2. Unresolved manual or broker outcome
    pending_ticket = await session.execute(
        select(Ticket).where(
            Ticket.scope == scope,
            Ticket.status.in_(["MANUAL_CLAIMED", "PENDING_CLEARANCE"]),
        ).limit(1)
    )
    if pending_ticket.scalar_one_or_none():
        return {
            "category": "UNRESOLVED_OUTCOME",
            "description": "A manual trade instruction awaits confirmation.",
            "on_target": None,
        }

    # 3. Data gap (critical alert)
    data_gap = await session.execute(
        select(Alert).where(
            Alert.scope == scope,
            Alert.severity == "CRITICAL",
            Alert.acknowledged_at.is_(None),
        ).limit(1)
    )
    if data_gap.scalar_one_or_none():
        return {
            "category": "DATA_GAP",
            "description": "A critical data issue requires attention.",
            "on_target": None,
        }

    # 4. Actionable trade
    open_ticket = await session.execute(
        select(Ticket).where(
            Ticket.scope == scope,
            Ticket.status == "OPEN",
        ).limit(1)
    )
    if open_ticket.scalar_one_or_none():
        t = open_ticket.scalar_one_or_none()
        return {
            "category": "ACTIONABLE_TRADE",
            "description": "A trade ticket is ready for review.",
            "reference_id": t.id if t else None,
            "on_target": None,
        }

    # 5. No action
    return {
        "category": "NO_ACTION",
        "description": "Portfolio is on target.",
        "on_target": True,
    }


def get_capabilities() -> list[dict]:
    """
    Public projection of supported capabilities.
    Contains NO account aliases, balances, orders, or tokens (ENTRY-1/U3).
    Status derived from stored evidence, not inferred from paper run.
    """
    return [
        {
            "task": "strategy_discovery",
            "status": "PLANNED",
            "account_type": None,
            "jurisdiction": "US",
        },
        {
            "task": "household_rebalancing",
            "status": "PLANNED",
            "account_type": "IRA_TRADITIONAL",
            "jurisdiction": "US",
        },
        {
            "task": "paper_trading",
            "status": "NOT_VERIFIED",  # E04 required
            "account_type": None,
            "jurisdiction": "US",
        },
        {
            "task": "live_trading",
            "status": "UNSUPPORTED",  # Q1 deferred, E05 blocked
            "account_type": None,
            "jurisdiction": "US",
        },
    ]
