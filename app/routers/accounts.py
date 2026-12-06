from __future__ import annotations

import base64
import binascii
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.brokers import alpaca_paper as alpaca
from app.config import settings
from app.database import get_db
from app.models.account import Account, SourceDocument
from app.models.activity import ActivityEvent
from app.models.employer_plan import EmployerPlan
from app.schemas.accounts import (
    AccountListOut,
    AccountOut,
    EnrollAccountIn,
    EvidenceUpload,
    TaxLotOut,
)
from app.services import account_service
from app.services import statement_intake as intake
from app.services.audit import append_audit_event
from app.services.desk_commands import IntentKey, run_command

router = APIRouter(prefix="/accounts", tags=["accounts"])


@router.post("/{account_id}/imports", status_code=201, operation_id="stageAccountImport")
async def stage_import(
    account_id: str,
    body: intake.PlanImport,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    account = await account_service.require_account(db, account_id, user.scope)
    if account.disconnected_at or account.type not in {"IRA_ROTH", "IRA_TRADITIONAL", "TAXABLE"}:
        raise HTTPException(409, {"error": "ACTIVE_BROKERAGE_OR_IRA_REQUIRED"})
    return await run_command(
        db,
        user,
        "stageAccountImport",
        account_id,
        key,
        body.model_dump(mode="json"),
        lambda: intake.preview_account(db, user, account_id, body),
    )


def view(a: Account) -> AccountOut:
    linked = (
        a.method == "BROKER_READ"
        and a.provider == "ALPACA"
        and settings.ENVIRONMENT == "paper"
        and settings.TRADING_MODE == "PAPER"
        and a.broker_account_ref
        and not a.disconnected_at
    )
    return AccountOut(
        accountId=a.id,
        alias=a.name,
        accountType=a.type,
        provider=a.provider or "UNKNOWN",
        mode=settings.TRADING_MODE.value,
        capabilities=["BROKER_READ"] if linked else [],
        connectionState="REVOKED"
        if a.disconnected_at
        else "MANUAL"
        if a.method == "MANUAL"
        else "CONNECTED"
        if linked
        else "UNAVAILABLE",
        lastObservedAt=a.connected_at if linked else None,
    )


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
    return AccountListOut(
        items=[view(a) for a in rows[:100]], nextCursor=rows[99].id if len(rows) > 100 else None
    )


@router.post("", response_model=AccountOut, status_code=201, operation_id="enrollAccount")
async def enroll_account(
    body: EnrollAccountIn,
    key: IntentKey,
    response: Response,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountOut:
    async def create():
        ref = None
        if body.method == "BROKER_READ":
            if body.provider != "ALPACA" or body.accountType != "TAXABLE":
                raise HTTPException(422, {"error": "UNSUPPORTED_BROKER_BINDING"})
            ref = await alpaca.identity()
        a = Account(
            id=str(uuid4()),
            scope=user.scope,
            type=body.accountType,
            name=body.alias,
            provider=body.provider,
            method=body.method,
            broker_account_ref=ref,
            connected_at=datetime.now(UTC) if ref else None,
        )
        db.add(a)
        from sqlalchemy.exc import IntegrityError

        try:
            await db.flush()
        except IntegrityError:
            if ref:
                raise HTTPException(409, {"error": "ALPACA_ACCOUNT_ALREADY_ENROLLED"}) from None
            raise
        if a.type == "PLAN_401K":
            db.add(
                EmployerPlan(
                    id=a.id,
                    scope=user.scope,
                    account_id=a.id,
                    provider=body.provider,
                    plan_name=a.name,
                    plan_type="401K",
                )
            )
        db.add(
            ActivityEvent(
                id=str(uuid4()),
                scope=user.scope,
                account_id=a.id,
                reference_id=a.id,
                description="Alpaca paper account linked." if ref else "Manual account enrolled.",
                event_type="ACCOUNT_ENROLLED",
            )
        )
        await append_audit_event(
            db, scope=user.scope, actor=user.id, event_type="ACCOUNT_ENROLLED", causal_refs=[a.id]
        )
        return view(a).model_dump(mode="json")

    result = AccountOut.model_validate(
        await run_command(db, user, "enrollAccount", "", key, body.model_dump(), create)
    )
    if result.accountType == "PLAN_401K":
        response.headers["Link"] = (
            f'</api/v1/employer-plans/{result.accountId}/menu>; rel="plan-menu"'
        )
    return result


@router.post("/{account_id}/sync", status_code=202, operation_id="requestAccountSync")
async def sync_account(
    account_id: str,
    key: IntentKey,
    tasks: BackgroundTasks,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    from app.services import paper_sync

    result = await paper_sync.queue(db, user, account_id, key, "requestAccountSync", {})
    tasks.add_task(paper_sync.process, result["operationId"], user.scope)
    return result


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
        db.add(
            SourceDocument(
                id=ref,
                account_id=account_id,
                actor=user.id,
                kind=body.sourceType,
                source_date=body.sourceDate,
                filename=body.filename,
                media_type=body.mediaType,
                content=content,
                digest=digest,
            )
        )
        await append_audit_event(
            db,
            scope=user.scope,
            actor=user.id,
            event_type="EVIDENCE_STAGED",
            causal_refs=[account_id, ref],
        )
        return dict(
            evidenceRef=ref,
            accountId=account_id,
            state="STAGED",
            digest=digest,
            reasonCodes=["PARTICIPANT_PROVIDED"],
        )

    return await run_command(db, user, "stageEvidence", account_id, key, terms, stage)


@router.get("/{account_id}/lots", response_model=list[TaxLotOut])
async def list_tax_lots(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[TaxLotOut]:
    lots = await account_service.list_tax_lots(db, account_id, user.scope)
    return [
        TaxLotOut(
            id=l.id,
            holding_id=l.holding_id,
            lot_date=l.lot_date,
            quantity=l.quantity,
            cost_basis_per_share=l.cost_basis_per_share,
        )
        for l in lots  # noqa: E741
    ]


@router.get("/{account_id}/broker-observations", operation_id="getPaperBrokerObservations")
async def broker_observations(
    account_id: str,
    fillCursor: str | None = None,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    return await alpaca.observations(
        await account_service.require_account(db, account_id, user.scope), fillCursor
    )


@router.get("/{account_id}/history", operation_id="listEquityHistory")
async def list_equity_history(
    account_id: str,
    period: Literal["1D", "1W", "1M", "3M", "6M", "1A"] | None = None,
    timeframe: Literal["1Min", "5Min", "15Min", "1H", "1D"] | None = None,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    a = await account_service.require_account(db, account_id, user.scope)
    return await alpaca.history(a, period=period, timeframe=timeframe)


_ActivityType = Literal[
    "FILL", "DIV", "CSD", "CSW", "TRANS", "JNLC", "JNLS", "REORG", "SSO"
]


@router.get("/{account_id}/activities", operation_id="listAccountActivities")
async def list_account_activities(
    account_id: str,
    activity_type: _ActivityType = "FILL",
    cursor: str | None = None,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    a = await account_service.require_account(db, account_id, user.scope)
    return await alpaca.account_activities(a, activity_type, cursor)


@router.get("/{account_id}/config", operation_id="getAccountConfig")
async def get_account_config(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    a = await account_service.require_account(db, account_id, user.scope)
    return await alpaca.account_config(a)
