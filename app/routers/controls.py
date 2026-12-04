from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.gate import TradingGate
from app.services.audit import append_audit_event

router = APIRouter(prefix="/controls", tags=["controls"])


async def _get_gate(db: AsyncSession, scope: str) -> TradingGate | None:
    env, install = scope.split(":", 1) if ":" in scope else (scope, "")
    result = await db.execute(
        select(TradingGate).where(
            TradingGate.environment == env,
            TradingGate.installation_id == install,
        )
    )
    return result.scalar_one_or_none()


@router.get("", response_model=dict)
async def get_controls(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> dict:
    gate = await _get_gate(db, user.scope)
    return {
        "scope": user.scope,
        "gate_status": gate.gate_status if gate else "CLOSED",
        "trading_mode": settings.TRADING_MODE.value,
        "bot_mode": settings.BOT_MODE.value,
    }


@router.post("/freeze", response_model=dict)
async def freeze_entries(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> dict:
    """Close the new-entry gate. Preserves existing protection (X7, C8)."""
    env, installation = user.scope.split(":", 1)
    await db.execute(
        insert(TradingGate)
        .values(
            environment=env, installation_id=installation, gate_status="FROZEN", updated_by=user.id
        )
        .on_conflict_do_update(
            index_elements=["environment", "installation_id"],
            set_={"gate_status": "FROZEN", "updated_by": user.id},
        )
    )
    await append_audit_event(db, scope=user.scope, actor=user.id, event_type="ENTRY_GATE_FROZEN")
    return {"scope": user.scope, "gate_status": "FROZEN"}


@router.post("/reopen", response_model=dict)
async def reopen_entries(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> dict:
    """Reopen requires authorized actor + evidence (be-settings). Stub for WP08."""
    raise HTTPException(
        503,
        {
            "error": "REOPEN_REQUIRES_EVIDENCE",
            "message": "Gate reopening requires authorized actor and incident-specific evidence (WP08).",  # noqa: E501
        },
    )
