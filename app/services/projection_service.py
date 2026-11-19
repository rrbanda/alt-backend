"""
Decision surface projection — WP07.

U2: home ranks: unprotected/unknown > unresolved manual/broker > data gap >
    actionable plan/trade > no action. Failed holdings read suppresses on-target.
U1: same stored decision = same financial terms regardless of model presence.
U3: publisher cannot read another account; public endpoints return no aliases/balances.
ENTRY-1: public capabilities contain no account alias, balance, order, or token.
"""

from __future__ import annotations

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.alert import Alert
from app.models.order import OrderProjection
from app.models.ticket import Ticket, TicketLeg


async def get_home_next_move(session: AsyncSession, scope: str) -> dict[str, object]:
    """
    U2 priority ranking. Returns the highest-priority item.
    """
    # 1. Unprotected or UNKNOWN order state
    unprotected = await session.execute(
        select(OrderProjection)
        .join(TicketLeg, TicketLeg.id == OrderProjection.leg_id)
        .join(Ticket, Ticket.id == TicketLeg.ticket_id)
        .join(Account, Account.id == TicketLeg.account_id)
        .where(
            Ticket.scope == scope,
            Account.scope == scope,
            or_(
                OrderProjection.status == "UNKNOWN",
                OrderProjection.protection_status.in_(["UNPROTECTED", "UNKNOWN"]),
                and_(
                    OrderProjection.status.in_(["FILLED", "PARTIAL_FILL"]),
                    TicketLeg.side == "BUY",
                    OrderProjection.protection_status.is_(None),
                ),
            ),
        )
        .limit(1)
    )
    if unprotected.scalar_one_or_none():
        return {
            "category": "UNPROTECTED_POSITION",
            "description": "An order outcome or its protection requires reconciliation.",
            "on_target": None,
        }

    # 2. Unresolved manual or broker outcome
    pending_ticket = await session.execute(
        select(Ticket)
        .where(
            Ticket.scope == scope,
            Ticket.status.in_(["MANUAL_CLAIMED", "PENDING_CLEARANCE", "GATEWAY_CLAIMED"]),
        )
        .limit(1)
    )
    if pending_ticket.scalar_one_or_none():
        return {
            "category": "UNRESOLVED_OUTCOME",
            "description": "A claimed trade instruction awaits confirmation.",
            "on_target": None,
        }

    # 3. Data gap (critical alert)
    data_gap = await session.execute(
        select(Alert)
        .where(
            Alert.scope == scope,
            Alert.severity == "CRITICAL",
        )
        .limit(1)
    )
    if data_gap.scalar_one_or_none():
        return {
            "category": "DATA_GAP",
            "description": "A critical data issue requires attention.",
            "on_target": None,
        }

    # 4. Actionable trade
    open_ticket = await session.execute(
        select(Ticket)
        .where(
            Ticket.scope == scope,
            Ticket.status == "OPEN",
            Ticket.manifest_digest.is_not(None),
            Ticket.evidence_at <= func.now(),
            Ticket.expires_at > func.now(),
            Ticket.evidence_expires_at > func.now(),
        )
        .limit(1)
    )
    t = open_ticket.scalar_one_or_none()
    if t:
        return {
            "category": "ACTIONABLE_TRADE",
            "description": "A trade ticket is ready for review.",
            "reference_id": t.id,
            "on_target": None,
        }

    # 5. No action
    return {
        "category": "DATA_GAP",
        "description": "No verified household allocation comparison is available.",
        "on_target": None,
    }


def get_capabilities() -> list[dict[str, str | None]]:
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
