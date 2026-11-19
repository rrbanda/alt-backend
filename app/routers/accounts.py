from __future__ import annotations

from uuid import uuid4
import base64
import binascii
from hashlib import sha256

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.account import Account, SourceDocument
from app.models.activity import ActivityEvent
from app.models.employer_plan import EmployerPlan
from app.services.audit import append_audit_event
from app.services.desk_commands import IntentKey, run_command
from app.schemas.accounts import AccountListOut, AccountOut, EnrollAccountIn, EvidenceUpload, HoldingOut, TaxLotOut
from app.services import account_service

router = APIRouter(prefix="/accounts", tags=["accounts"])


def view(a: Account) -> AccountOut:
    return AccountOut(accountId=a.id, alias=a.name, accountType=a.type,
                      provider=a.provider or "UNKNOWN", mode=settings.TRADING_MODE.value,
                      capabilities=[], connectionState="REVOKED" if a.disconnected_at else
                      "MANUAL" if a.method == "MANUAL" else "UNAVAILABLE", lastObservedAt=None)


@router.get("", response_model=AccountListOut, operation_id="listAccounts")
async def list_accounts(
    cursor: str | None = None,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountListOut:
    query = select(Account).where(Account.scope == user.scope)
    if cursor is not None:
        if not await db.scalar(query.where(Account.id == cursor)):
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        query = query.where(Account.id > cursor)
    rows = (await db.scalars(query.order_by(Account.id).limit(101))).all()
    return AccountListOut(items=[view(a) for a in rows[:100]],
                          nextCursor=rows[99].id if len(rows) > 100 else None)


@router.post("", response_model=AccountOut, status_code=201, operation_id="enrollAccount")
async def enroll_account(
    body: EnrollAccountIn,
    key: IntentKey,
    response: Response,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountOut:
    async def create():
        if body.method != "MANUAL":
            raise HTTPException(503, {"error": "BROKER_BINDING_UNAVAILABLE"})
        a = Account(id=str(uuid4()), scope=user.scope, type=body.accountType, name=body.alias,
                    provider=body.provider, method=body.method)
        db.add(a)
        await db.flush()
        if a.type == "PLAN_401K":
            db.add(EmployerPlan(id=a.id, scope=user.scope, account_id=a.id,
                                provider=body.provider, plan_name=a.name, plan_type="401K"))
        db.add(ActivityEvent(id=str(uuid4()), scope=user.scope, account_id=a.id,
                             reference_id=a.id, description="Manual account enrolled.",
                             event_type="ACCOUNT_ENROLLED"))
        await append_audit_event(db, scope=user.scope, actor=user.id, event_type="ACCOUNT_ENROLLED",
                                 causal_refs=[a.id])
        return view(a).model_dump(mode="json")

    result = AccountOut.model_validate(await run_command(
        db, user, "enrollAccount", "", key, body.model_dump(), create))
    if result.accountType == "PLAN_401K":
        response.headers["Link"] = f'</api/v1/employer-plans/{result.accountId}/menu>; rel="plan-menu"'
    return result


@router.post("/{account_id}/sync", response_model=AccountOut)
async def sync_account(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountOut:
    await account_service.require_account(db, account_id, user.scope)
    raise HTTPException(503, {"error": "BROKER_READ_UNAVAILABLE"})


@router.post("/{account_id}/disconnect", response_model=AccountOut)
async def disconnect_account(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountOut:
    a = await account_service.disconnect_account(db, account_id, user.scope)
    return view(a)


@router.post("/{account_id}/evidence", status_code=201, operation_id="stageEvidence")
async def stage_evidence(
    account_id: str,
    body: EvidenceUpload,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await account_service.require_account(db, account_id, user.scope)
    try:
        content = base64.b64decode(body.contentBase64, validate=True)
        if len(content) > 10 * 1024 * 1024 or not content:
            raise ValueError()
        if body.mediaType in ("text/plain", "text/csv", "application/json"):
            if "\x00" in content.decode("utf-8"):
                raise ValueError()
            if body.mediaType == "application/json":
                import json
                json.loads(content)
        elif body.mediaType != "application/pdf" or not content.startswith(b"%PDF-"):
            raise ValueError()
    except (ValueError, binascii.Error, RecursionError):
        raise HTTPException(422, {"error": "INVALID_EVIDENCE_CONTENT"}) from None
    digest = sha256(content).hexdigest()
    terms = body.model_dump(mode="json", exclude={"contentBase64"}) | {"digest": digest}
    async def stage():
        ref = str(uuid4())
        db.add(SourceDocument(id=ref, account_id=account_id, actor=user.id, kind=body.sourceType,
                              source_date=body.sourceDate, filename=body.filename,
                              media_type=body.mediaType, content=content, digest=digest))
        await append_audit_event(db, scope=user.scope, actor=user.id, event_type="EVIDENCE_STAGED",
                                 causal_refs=[account_id, ref])
        return dict(evidenceRef=ref, accountId=account_id, state="STAGED", digest=digest,
                    reasonCodes=["PARTICIPANT_PROVIDED"])
    return await run_command(db, user, "stageEvidence", account_id, key, terms, stage)


@router.get("/{account_id}/lots", response_model=list[TaxLotOut])
async def list_tax_lots(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[TaxLotOut]:
    lots = await account_service.list_tax_lots(db, account_id, user.scope)
    return [TaxLotOut(id=l.id, holding_id=l.holding_id, lot_date=l.lot_date,
                      quantity=l.quantity, cost_basis_per_share=l.cost_basis_per_share)
            for l in lots]


@router.get("/{account_id}/history", response_model=list[HoldingOut])
async def list_equity_history(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[HoldingOut]:
    await account_service.require_account(db, account_id, user.scope)
    raise HTTPException(503, {"error": "EQUITY_HISTORY_UNAVAILABLE"})
