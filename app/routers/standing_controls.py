"""Local Paper desk bridge; the existing grant service owns authorization and risk decisions."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import get_db
from app.models.account import Account
from app.research.decisions import digest
from app.services import standing_grant as grant
from app.services.desk_commands import IntentKey, run_command
from app.services.validation_book import account_sample

router = APIRouter(prefix="/controls/standing-paper", tags=["controls"])


class Choices(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    swing: bool
    marketFallback: bool


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Confirm(Decision):
    policy: dict


async def binding(db, user):
    s = settings
    if (
        not s.MOMENTUM_STANDING_PAPER
        or s.BOT_MODE != "DISABLED"
        or s.MOMENTUM_VALIDATION_WORKER
        or s.POSTFILL_PAPER_ENABLED
        or s.PAPER_AUTO_APPROVE
        or s.MOMENTUM_PAPER_AUTO
        or s.ENVIRONMENT != "paper"
        or s.TRADING_MODE != "PAPER"
        or s.INSTALLATION_ID != "local-strategy-shadow"
        or not s.MOMENTUM_VALIDATION_ACCOUNT_ID
        or s.ALPACA_BASE_URL.rstrip("/") != paper.PAPER
    ):
        raise HTTPException(503, {"error": "LOCAL_PAPER_CONTROL_NOT_CONFIGURED"})
    if user.id != s.OWNER_SUBJECT or user.scope != s.gate_scope:
        raise HTTPException(403, {"error": "OWNER_REQUIRED"})
    a = (
        await db.scalars(
            select(Account).where(
                Account.scope == user.scope,
                Account.broker_account_ref == s.MOMENTUM_VALIDATION_ACCOUNT_ID,
                Account.disconnected_at.is_(None),
            )
        )
    ).one_or_none()
    if not a:
        raise HTTPException(409, {"error": "ACCOUNT_BINDING_CHANGED"})
    paper.assert_binding(a)
    return a.id, a.broker_account_ref


@router.post("/preview", operation_id="previewStandingPaper")
async def preview(
    body: Choices,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    desk, n = await binding(db, user)
    try:
        await grant.pinned(db, user.scope, desk, n)
        await paper.identity(n)
        b = grant.policy(user.scope, desk, n, datetime.now(UTC), body.swing, body.marketFallback)
        return dict(status="PREVIEW_ONLY", policy=b, digest=digest(b))
    except ValueError as exc:
        raise HTTPException(409, {"error": "STANDING_PREVIEW_BLOCKED"}) from exc


@router.post("/enable", operation_id="enableStandingPaper")
async def enable(
    body: Confirm,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    desk, n = await binding(db, user)
    b = body.policy
    try:
        if (b.get("scope"), b.get("desk"), b.get("account"), b.get("owner")) != (
            user.scope,
            desk,
            n,
            user.id,
        ) or digest(b) != body.digest:
            raise ValueError("REVIEW_BINDING_CHANGED")
        snap = await account_sample(n)

        async def confirm():
            return dict(
                standingGrant=await grant.enable(
                    db, user, b, body.digest, snap=snap, now=datetime.now(UTC)
                )
            )

        return await run_command(
            db, user, "enableStandingPaper", desk, key, body.model_dump(), confirm
        )
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(409, {"error": "STANDING_ENABLE_REJECTED"}) from exc


@router.post("/disable", operation_id="disableStandingPaper")
async def disable(
    body: Decision,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    desk, n = await binding(db, user)

    async def stop():
        return dict(disabled=await grant.disable(db, user, desk, n, body.digest, datetime.now(UTC)))

    return await run_command(db, user, "disableStandingPaper", desk, key, body.model_dump(), stop)
