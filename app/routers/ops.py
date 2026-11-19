from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.reconciliation import Reconciliation
from app.schemas.ops import SettlementOut
from app.services import ops_service, paper_sync
from app.services.desk_commands import IntentKey

router = APIRouter(tags=["operations"])


@router.get("/diagnostics", operation_id="listDiagnostics")
async def list_diagnostics(user: User = Depends(require_auth), cursor: str | None = None):
    if cursor is not None:
        raise HTTPException(400, {"error": "INVALID_CURSOR"})
    return dict(
        nextCursor=None,
        items=[
            dict(
                component=d["component"],
                state="UNKNOWN",
                observedAt=d["checked_at"],
                lastSuccessfulAt=None,
                reasonCodes=["NO_CURRENT_PROBE"],
            )
            for d in ops_service.get_diagnostics()
        ],
    )


@router.get("/reconciliations", operation_id="listReconciliations")
async def list_reconciliations(
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
    accountId: str | None = None,
    cursor: str | None = None,
):
    q = select(Reconciliation).where(
        Reconciliation.scope == user.scope, Reconciliation.account_id.is_not(None)
    )
    if accountId:
        q = q.where(Reconciliation.account_id == accountId)
    if cursor:
        if not await db.scalar(q.where(Reconciliation.id == cursor)):
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        q = q.where(Reconciliation.id > cursor)
    rows = (await db.scalars(q.order_by(Reconciliation.id).limit(101))).all()
    return dict(
        items=[paper_sync.receipt(r) for r in rows[:100]],
        nextCursor=rows[99].id if len(rows) > 100 else None,
    )


class ReconcileCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    accountId: str
    facts: list[str]
    reason: str


@router.post("/reconciliations", operation_id="requestReconciliation", status_code=202)
async def request_reconciliation(
    body: ReconcileCommand,
    key: IntentKey,
    tasks: BackgroundTasks,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    result = await paper_sync.queue(
        db, user, body.accountId, key, "requestReconciliation", body.model_dump()
    )
    tasks.add_task(paper_sync.process, result["runId"], user.scope)
    return result


@router.get("/reconciliations/{rec_id}", operation_id="getReconciliation")
async def get_reconciliation(
    rec_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
):
    r = await db.scalar(
        select(Reconciliation).where(
            Reconciliation.scope == user.scope, Reconciliation.id == rec_id
        )
    )
    if not r or not r.account_id:
        raise HTTPException(404, {"error": "RUN_NOT_FOUND"})
    return paper_sync.receipt(r)


@router.get("/settlements", response_model=list[SettlementOut])
async def list_settlements(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> list[SettlementOut]:
    settlements = await ops_service.list_settlements(db, user.scope)
    return [
        SettlementOut(
            id=s.id,
            scope=s.scope,
            account_id=s.account_id,
            instrument_id=s.instrument_id,
            quantity=s.quantity,
            settle_date=s.settle_date,
            status=s.status,
        )  # type: ignore[arg-type]
        for s in settlements
    ]


@router.post("/settlements/reconcile", response_model=dict)
async def request_settlement_review(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> dict:
    raise HTTPException(503, {"error": "SETTLEMENT_WORKER_UNAVAILABLE"})
