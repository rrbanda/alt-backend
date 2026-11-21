"""AR-002: desk transport for the dedicated, operator-signed Alpaca Paper gateway."""

from typing import Annotated

from cryptography.exceptions import InvalidSignature
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.brokers import paper_probe as gateway
from app.config import settings
from app.database import get_db
from app.models.account import CommandResult
from app.services.desk_commands import IntentKey, command_binding, run_command
from app.research.decisions import digest

router = APIRouter(prefix="/paper-orders", tags=["Paper orders"])
Owner = Annotated[User, Depends(require_auth)]
DB = Annotated[AsyncSession, Depends(get_db)]


class Preview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")
    limitUsd: str = Field(pattern=r"^(0|[1-9][0-9]{0,3})(\.[0-9]{1,2})?$")


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    previewKey: str = Field(min_length=1, max_length=128)
    signatureHex: str = Field(pattern=r"^[0-9a-fA-F]{128}$")


def check_install(user):
    if (
        settings.ENVIRONMENT != "paper"
        or settings.TRADING_MODE != "PAPER"
        or not settings.INSTALLATION_ID.startswith("paper-probe-")
        or user.scope != settings.gate_scope
    ):
        raise HTTPException(403, {"error": "PAPER_SANDBOX_REQUIRED"})


@router.post("/preview", operation_id="previewSimplePaperOrder")
async def preview(body: Preview, key: IntentKey, user: Owner, db: DB):
    check_install(user)
    args = body.model_dump()
    existing = await db.get(
        CommandResult, command_binding(user, "previewSimplePaperOrder", "", key)
    )
    if existing:
        if existing.digest != digest(args):
            raise HTTPException(409, {"error": "IDEMPOTENCY_CONFLICT"})
        return existing.result
    await db.rollback()
    try:
        t = await gateway.prepare(body.symbol, body.limitUsd)
    except ValueError as e:
        raise HTTPException(
            409, {"error": "PAPER_PREVIEW_UNAVAILABLE", "message": str(e)}
        ) from None

    async def save():
        return dict(
            previewKey=key, canonicalManifest=t.canonical().decode(), clientOrderId=t.clientOrderId
        )

    return await run_command(db, user, "previewSimplePaperOrder", "", key, args, save)


@router.post("/submit", operation_id="submitSimplePaperOrder")
async def submit(body: Approval, key: IntentKey, user: Owner, db: DB):
    check_install(user)
    stored = await db.get(
        CommandResult, command_binding(user, "previewSimplePaperOrder", "", body.previewKey)
    )
    if not stored:
        raise HTTPException(404, {"error": "PREVIEW_NOT_FOUND"})
    t = gateway.Terms.model_validate_json(stored.result["canonicalManifest"])
    if key != t.clientOrderId:
        raise HTTPException(409, {"error": "USE_PREVIEW_CLIENT_ORDER_ID"})
    await db.rollback()
    try:
        return await gateway.submit(t, body.signatureHex)
    except InvalidSignature:
        raise HTTPException(403, {"error": "INVALID_ORDER_SIGNATURE"}) from None
    except ValueError as e:
        raise HTTPException(409, {"error": "PAPER_ORDER_CONFLICT", "message": str(e)}) from None


@router.get("/status", operation_id="readSimplePaperOrder")
async def status(user: Owner):
    check_install(user)
    try:
        return await gateway.reconcile()
    except ValueError:
        raise HTTPException(404, {"error": "PAPER_ORDER_NOT_FOUND"}) from None
