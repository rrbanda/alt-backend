"""API-controlled trading on/off gate and autonomous trading status."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.alert import Alert
from app.models.gate import TradingApproval
from app.models.momentum_worker import MomentumRunPosition
from app.models.risk import RiskSnapshot
from app.services.audit import append_audit_event

router = APIRouter(prefix="/controls/trading", tags=["trading-controls"])
Owner = Annotated[User, Depends(require_auth)]
DB = Annotated[AsyncSession, Depends(get_db)]

SLEEVE_POLICY = "STANDING_SHARED_SLEEVE_V1"


async def _status(db: AsyncSession, scope: str) -> dict:
    now = datetime.now(UTC)

    # Grant active
    grant_active = bool(
        await db.scalar(
            text("""select exists(select 1 from standing_grants
                    where scope=:s and disabled_at is null
                      and (expires is null or expires > now()))"""),
            {"s": scope},
        )
    )

    # Trading approved (absence of row = approved by default)
    approval = await db.scalar(
        select(TradingApproval.approved).where(TradingApproval.scope == scope)
    )
    trading_approved = approval if approval is not None else True

    # Latest sleeve risk mark (drawdown / daily loss state)
    mark = await db.scalar(
        select(RiskSnapshot.momentum_marks)
        .where(
            RiskSnapshot.scope == scope + ":standing-sleeve",
            RiskSnapshot.momentum_marks["sourcePolicy"].as_string() == SLEEVE_POLICY,
        )
        .order_by(RiskSnapshot.as_of_utc.desc())
        .limit(1)
    )
    drawdown_latched = mark.get("drawdownLatched", False) if mark else None
    daily_loss_paused = mark.get("dailyLossPaused", False) if mark else None
    sleeve_equity = mark.get("equity") if mark else None

    # Unresolved CRITICAL alerts
    unresolved_alerts = await db.scalar(
        select(func.count(Alert.id)).where(
            Alert.scope == scope,
            Alert.severity == "CRITICAL",
            Alert.acknowledged_at.is_(None),
        )
    )

    # Open positions (not closed, not skipped)
    open_positions = await db.scalar(
        select(func.count(MomentumRunPosition.id)).where(
            MomentumRunPosition.scope == scope,
            MomentumRunPosition.state.not_in(["CLOSED", "ENTRY_SKIPPED"]),
        )
    )

    return {
        "scope": scope,
        "grantActive": grant_active,
        "tradingApproved": trading_approved,
        "trading": grant_active and trading_approved,
        "drawdownLatched": drawdown_latched,
        "dailyLossPaused": daily_loss_paused,
        "sleeveEquityUsd": sleeve_equity,
        "unresolvedCriticalAlerts": unresolved_alerts or 0,
        "openPositions": open_positions or 0,
        "config": {
            "latchAutoRecovery": settings.PAPER_LATCH_AUTO_RECOVER,
            "alertAutoAck": settings.PAPER_AUTO_ACK_ALERTS,
            "freePaperGrant": settings.GRANT_FREE_PAPER,
            "grantAutoIssue": bool(settings.PAPER_CLI_UNTIL_DISABLED),
        },
        "observedAt": now.isoformat(),
    }


@router.get("", operation_id="getTradingStatus")
async def get_trading_status(user: Owner, db: DB) -> dict:
    """
    Returns the full autonomous trading system status in a single call.

    - grantActive: standing grant exists and is not disabled/expired
    - tradingApproved: API-controlled on/off gate (enable/disable endpoints below)
    - trading: true only when both grant and approval are active
    - drawdownLatched: equity fell 8%+ from peak (sticky; cleared by latch auto-recovery)
    - dailyLossPaused: session loss exceeded daily threshold
    - unresolvedCriticalAlerts: count of unacknowledged CRITICAL alerts
    - openPositions: positions currently managed by the executor
    - config: current autonomous-mode configuration flags (read-only, set via env)
    """
    return await _status(db, user.scope)


@router.post("/enable", operation_id="enableTrading", status_code=200)
async def enable_trading(user: Owner, db: DB) -> dict:
    """
    Enable new entry allocations. Sets trading_approved=True for this scope.
    Takes effect within 2 seconds (next executor wake cycle).
    """
    now = datetime.now(UTC)
    await db.execute(
        pg_insert(TradingApproval)
        .values(scope=user.scope, approved=True, updated_at=now, updated_by=user.id)
        .on_conflict_do_update(
            index_elements=["scope"],
            set_={"approved": True, "updated_at": now, "updated_by": user.id},
        )
    )
    await append_audit_event(
        db, scope=user.scope, actor=user.id, event_type="TRADING_ENABLED"
    )
    return await _status(db, user.scope)


@router.post("/disable", operation_id="disableTrading", status_code=200)
async def disable_trading(user: Owner, db: DB) -> dict:
    """
    Block new entry allocations. Sets trading_approved=False for this scope.
    Takes effect within 2 seconds (next executor wake cycle).
    Existing open positions continue to be managed (OCO, exits).
    """
    now = datetime.now(UTC)
    await db.execute(
        pg_insert(TradingApproval)
        .values(scope=user.scope, approved=False, updated_at=now, updated_by=user.id)
        .on_conflict_do_update(
            index_elements=["scope"],
            set_={"approved": False, "updated_at": now, "updated_by": user.id},
        )
    )
    await append_audit_event(
        db, scope=user.scope, actor=user.id, event_type="TRADING_DISABLED"
    )
    return await _status(db, user.scope)
