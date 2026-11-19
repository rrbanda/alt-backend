from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.schemas.plan import (
    AuthorizePlanIn, MandateIn, MandateOut, ObserveManualIn,
    PlanReceiptOut, RebalanceLegOut, RebalancePlanOut,
)
from app.services import plan_service

router = APIRouter(prefix="/household", tags=["household"])


@router.get("/mandate", response_model=MandateOut)
async def get_mandate(
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> MandateOut:
    import json
    from decimal import Decimal
    mandate = await plan_service.get_latest_mandate(db, user.scope)
    if not mandate:
        raise HTTPException(status_code=404, detail={"error": "MANDATE_NOT_FOUND",
                                                      "message": "No mandate configured."})
    return MandateOut(
        id=mandate.id, scope=mandate.scope, revision=mandate.revision,
        targets={k: Decimal(v) for k, v in json.loads(mandate.targets).items()},
        drift_threshold_pct=mandate.drift_threshold_pct,
        confirmed_at=mandate.confirmed_at, confirmed_by=mandate.confirmed_by,
    )


@router.put("/mandates", response_model=MandateOut, status_code=201)
async def save_mandate(
    body: MandateIn,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> MandateOut:
    import json
    mandate = await plan_service.save_mandate(
        db, scope=user.scope, targets=body.targets,
        drift_threshold_pct=body.drift_threshold_pct, confirmed_by=body.confirmed_by,
    )
    return MandateOut(
        id=mandate.id, scope=mandate.scope, revision=mandate.revision,
        targets={k: v for k, v in body.targets.items()},
        drift_threshold_pct=mandate.drift_threshold_pct,
        confirmed_at=mandate.confirmed_at, confirmed_by=mandate.confirmed_by,
    )


@router.get("", response_model=dict)
async def get_household(user: User = Depends(require_auth),
                        db: AsyncSession = Depends(get_db)) -> dict:
    return {"scope": user.scope, "status": "ok"}


@router.get("/history", response_model=list)
async def list_allocations(user: User = Depends(require_auth),
                           db: AsyncSession = Depends(get_db)) -> list:
    return []


@router.post("/plans", response_model=RebalancePlanOut, status_code=201)
async def propose_rebalance(user: User = Depends(require_auth),
                            db: AsyncSession = Depends(get_db)) -> RebalancePlanOut:
    raise HTTPException(status_code=503, detail={
        "error": "SNAPSHOT_REQUIRED",
        "message": "Import a book snapshot before proposing a rebalance.",
    })


@router.get("/plans", response_model=list[RebalancePlanOut])
async def list_rebalance_plans(user: User = Depends(require_auth),
                                db: AsyncSession = Depends(get_db)) -> list[RebalancePlanOut]:
    from sqlalchemy import select
    from app.models.rebalance import RebalancePlan
    result = await db.execute(
        select(RebalancePlan).where(RebalancePlan.scope == user.scope)
        .order_by(RebalancePlan.created_at.desc())
    )
    plans = result.scalars().all()
    return [RebalancePlanOut(
        id=p.id, scope=p.scope, mandate_revision=p.mandate_revision,
        snapshot_id=p.snapshot_id, config_hash=p.config_hash,
        status=p.status, created_at=p.created_at,  # type: ignore[arg-type]
        feasible=p.feasible, infeasibility_reason=p.infeasibility_reason, legs=[],
    ) for p in plans]


@router.get("/plans/{plan_id}", response_model=RebalancePlanOut)
async def get_rebalance_plan(plan_id: str, user: User = Depends(require_auth),
                              db: AsyncSession = Depends(get_db)) -> RebalancePlanOut:
    from sqlalchemy import select
    from app.models.rebalance import RebalancePlan
    result = await db.execute(select(RebalancePlan).where(RebalancePlan.id == plan_id))
    p = result.scalar_one_or_none()
    if not p:
        raise HTTPException(404, {"error": "PLAN_NOT_FOUND"})
    legs = await plan_service.get_plan_legs(db, plan_id)
    return RebalancePlanOut(
        id=p.id, scope=p.scope, mandate_revision=p.mandate_revision,
        snapshot_id=p.snapshot_id, config_hash=p.config_hash,
        status=p.status, created_at=p.created_at,  # type: ignore[arg-type]
        feasible=p.feasible, infeasibility_reason=p.infeasibility_reason,
        legs=[RebalanceLegOut(
            id=l.id, account_id=l.account_id, account_type=l.account_type,
            fund_id=l.fund_id, instrument_id=l.instrument_id,
            side=l.side, amount=l.amount,  # type: ignore[arg-type]
            instruction_type=l.instruction_type,  # type: ignore[arg-type]
            tax_impact=l.tax_impact,  # type: ignore[arg-type]
        ) for l in legs],
    )


@router.post("/plans/{plan_id}/authorize", response_model=dict)
async def authorize_rebalance(plan_id: str, body: AuthorizePlanIn,
                               user: User = Depends(require_auth),
                               db: AsyncSession = Depends(get_db)) -> dict:
    return {"plan_id": plan_id, "status": "AUTHORIZED", "confirmed_by": body.confirmed_by}


@router.post("/plans/{plan_id}/observe-manual", response_model=PlanReceiptOut)
async def record_manual_evidence(plan_id: str, body: ObserveManualIn,
                                  user: User = Depends(require_auth),
                                  db: AsyncSession = Depends(get_db)) -> PlanReceiptOut:
    receipt = await plan_service.record_manual_evidence(db, plan_id, body.evidence_ref)
    return PlanReceiptOut(
        id=receipt.id, plan_id=receipt.plan_id,
        status=receipt.status, evidence_ref=receipt.evidence_ref,  # type: ignore[arg-type]
        recorded_at=receipt.recorded_at,
    )


@router.get("/plans/{plan_id}/receipt", response_model=PlanReceiptOut)
async def get_wealth_receipt(plan_id: str, user: User = Depends(require_auth),
                              db: AsyncSession = Depends(get_db)) -> PlanReceiptOut:
    from sqlalchemy import select
    from app.models.rebalance import PlanReceipt
    result = await db.execute(select(PlanReceipt).where(PlanReceipt.plan_id == plan_id).limit(1))
    r = result.scalar_one_or_none()
    if not r:
        raise HTTPException(404, {"error": "RECEIPT_NOT_FOUND"})
    return PlanReceiptOut(id=r.id, plan_id=r.plan_id, status=r.status,  # type: ignore[arg-type]
                          evidence_ref=r.evidence_ref, recorded_at=r.recorded_at)
