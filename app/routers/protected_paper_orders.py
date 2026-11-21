"""AR-002/BT1: owner-only HTTP ingress for independent protected paper tickets."""

from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.account import CommandResult
from app.services import protected_test as service
from app.services.desk_commands import IntentKey, command_binding, run_command
from app.services.ticket_service import canonical_manifest

router = APIRouter(prefix="/protected-paper-orders", tags=["Tickets"])
Owner = Annotated[User, Depends(require_auth)]
DB = Annotated[AsyncSession, Depends(get_db)]
Price = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,3})(\.[0-9]{1,4})?$")]
Key = Annotated[str, Field(min_length=1, max_length=128)]
PREVIEW = "previewProtectedPaperOrder"
AUTHORIZE = "authorizeProtectedPaperOrder"


class PreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    accountId: Key
    assetId: UUID
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")
    limitUsd: Price
    stopUsd: Price
    maxFeeUsd: str = Field(pattern=r"^(0|[1-9][0-9]{0,3})(\.[0-9]{1,18})?$")


class ApprovalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    previewKey: Key
    enrolledKeyId: Key
    signatureHex: str = Field(pattern=r"^[0-9a-fA-F]{128}$")


class PreviewOut(BaseModel):
    previewKey: str
    ticketId: str
    canonicalManifest: str
    manifestDigest: str


class AuthorizedOut(BaseModel):
    ticketId: str
    state: Literal["PENDING"]
    receiptUrl: str


def check(user):
    if (
        settings.ENVIRONMENT != "paper"
        or user.id != settings.OWNER_SUBJECT
        or user.scope != settings.gate_scope
    ):
        raise HTTPException(403, {"error": "PROTECTED_PAPER_INSTALLATION_REQUIRED"})
    try:
        service.guard()
    except ValueError:
        raise HTTPException(403, {"error": "PROTECTED_PAPER_INSTALLATION_REQUIRED"}) from None


@router.post("/preview", operation_id=PREVIEW, response_model=PreviewOut)
async def preview(body: PreviewIn, key: IntentKey, user: Owner, db: DB):
    check(user)

    async def work():
        if not 0 < Decimal(body.stopUsd) < Decimal(body.limitUsd):
            raise HTTPException(422, {"error": "INVALID_LIMIT_STOP_TERMS"})
        t, legs = await service.prepare(
            db,
            user,
            body.accountId,
            str(body.assetId),
            body.symbol,
            Decimal(body.limitUsd),
            Decimal(body.stopUsd),
            Decimal(body.maxFeeUsd),
        )
        return dict(
            previewKey=key,
            ticketId=t.id,
            canonicalManifest=canonical_manifest(t, [legs]).decode(),
            manifestDigest=t.manifest_digest,
        )

    return await run_command(db, user, PREVIEW, "", key, body.model_dump(mode="json"), work)


@router.post("/authorize", operation_id=AUTHORIZE, response_model=AuthorizedOut, status_code=202)
async def authorize(body: ApprovalIn, key: IntentKey, user: Owner, db: DB):
    check(user)
    stored = await db.get(CommandResult, command_binding(user, PREVIEW, "", body.previewKey))
    if not stored or not stored.result:
        raise HTTPException(404, {"error": "PROTECTED_PREVIEW_NOT_FOUND"})
    ticket_id = stored.result["ticketId"]
    if key != ticket_id:
        raise HTTPException(409, {"error": "USE_PREVIEW_TICKET_ID"})

    async def work():
        tid = await service.authorize_manifest(
            db,
            user,
            stored.result["canonicalManifest"].encode(),
            body.enrolledKeyId,
            body.signatureHex,
        )
        return dict(ticketId=tid, state="PENDING", receiptUrl=f"/api/v1/tickets/{tid}/receipt")

    return await run_command(db, user, AUTHORIZE, ticket_id, key, body.model_dump(), work)
