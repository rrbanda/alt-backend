from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.schemas.ops import DiagnosticOut, ReconciliationOut, RequestReconciliationIn, SettlementOut
from app.services import ops_service

router = APIRouter(tags=["operations"])


@router.get("/diagnostics", response_model=list[DiagnosticOut])
async def list_diagnostics(user: User = Depends(require_auth)) -> list[DiagnosticOut]:
    return [DiagnosticOut(**d) for d in ops_service.get_diagnostics()]


@router.get("/reconciliations", response_model=list[ReconciliationOut])
async def list_reconciliations(user: User = Depends(require_auth),
                                db: AsyncSession = Depends(get_db)) -> list[ReconciliationOut]:
    recs = await ops_service.list_reconciliations(db, user.scope)
    return [ReconciliationOut(id=r.id, scope=r.scope, account_id=r.account_id,
                              status=r.status, started_at=r.started_at,  # type: ignore[arg-type]
                              completed_at=r.completed_at, result=r.result) for r in recs]


@router.post("/reconciliations", response_model=ReconciliationOut, status_code=202)
async def request_reconciliation(body: RequestReconciliationIn,
                                  user: User = Depends(require_auth),
                                  db: AsyncSession = Depends(get_db)) -> ReconciliationOut:
    r = await ops_service.request_reconciliation(db, user.scope, body.account_id, body.note)
    return ReconciliationOut(id=r.id, scope=r.scope, account_id=r.account_id,
                             status=r.status, started_at=r.started_at,  # type: ignore[arg-type]
                             completed_at=r.completed_at, result=r.result)


@router.get("/reconciliations/{rec_id}", response_model=ReconciliationOut)
async def get_reconciliation(rec_id: str, user: User = Depends(require_auth),
                              db: AsyncSession = Depends(get_db)) -> ReconciliationOut:
    r = await ops_service.get_reconciliation(db, rec_id)
    return ReconciliationOut(id=r.id, scope=r.scope, account_id=r.account_id,
                             status=r.status, started_at=r.started_at,  # type: ignore[arg-type]
                             completed_at=r.completed_at, result=r.result)


@router.get("/settlements", response_model=list[SettlementOut])
async def list_settlements(user: User = Depends(require_auth),
                            db: AsyncSession = Depends(get_db)) -> list[SettlementOut]:
    settlements = await ops_service.list_settlements(db, user.scope)
    return [SettlementOut(id=s.id, scope=s.scope, account_id=s.account_id,
                          instrument_id=s.instrument_id, quantity=s.quantity,
                          settle_date=s.settle_date, status=s.status)  # type: ignore[arg-type]
            for s in settlements]


@router.post("/settlements/reconcile", response_model=dict)
async def request_settlement_review(user: User = Depends(require_auth),
                                     db: AsyncSession = Depends(get_db)) -> dict:
    return {"scope": user.scope, "status": "REVIEW_REQUESTED"}
