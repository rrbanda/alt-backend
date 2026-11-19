from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.rebalance import PlanReceipt, RebalancePlan
from app.schemas.plan import MandateOut, PlanReceiptOut, RebalanceLegOut, RebalancePlanOut
from app.services import plan_service

router = APIRouter(prefix="/household", tags=["household"])


@router.get("/mandate", response_model=MandateOut)
async def get_mandate(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> MandateOut:
    mandate = await plan_service.get_latest_mandate(db, user.scope)
    if not mandate:
        raise HTTPException(404, {"error": "MANDATE_NOT_FOUND"})
    return MandateOut.model_validate(
        {
            "id": mandate.id,
            "scope": mandate.scope,
            "revision": mandate.revision,
            "targets": json.loads(mandate.targets),
            "drift_threshold_pct": mandate.drift_threshold_pct,
            "confirmed_at": mandate.confirmed_at,
            "confirmed_by": mandate.confirmed_by,
        }
    )


@router.post("/mandates", response_model=MandateOut, status_code=201)
async def save_mandate(user: User = Depends(require_auth)) -> None:
    # Existing storage cannot preserve the user's account set, cash reserve or sale preference.
    raise HTTPException(503, {"error": "REVISION_BOUND_MANDATE_STORAGE_UNAVAILABLE"})


@router.get("", response_model=dict)
async def get_household(user: User = Depends(require_auth)) -> None:
    raise HTTPException(503, {"error": "RECONCILED_HOUSEHOLD_VALUATIONS_UNAVAILABLE"})


@router.get("/history", response_model=list)
async def list_allocations(user: User = Depends(require_auth)) -> None:
    raise HTTPException(503, {"error": "HISTORICAL_ALLOCATION_OBSERVATIONS_UNAVAILABLE"})


@router.post("/plans", response_model=RebalancePlanOut, status_code=201)
async def propose_rebalance(user: User = Depends(require_auth)) -> None:
    raise HTTPException(503, {"error": "QUALIFIED_HOUSEHOLD_BOOK_AND_MANDATE_REQUIRED"})


async def _plan_out(db: AsyncSession, plan: RebalancePlan) -> RebalancePlanOut:
    legs = await plan_service.get_plan_legs(db, plan.scope, plan.id)
    return RebalancePlanOut.model_validate(
        {
            "id": plan.id,
            "scope": plan.scope,
            "mandate_revision": plan.mandate_revision,
            "snapshot_id": plan.snapshot_id,
            "config_hash": plan.config_hash,
            "status": plan.status,
            "created_at": plan.created_at,
            "feasible": plan.feasible,
            "infeasibility_reason": plan.infeasibility_reason,
            "legs": [RebalanceLegOut.model_validate(leg, from_attributes=True) for leg in legs],
        }
    )


@router.get("/plans", response_model=list[RebalancePlanOut])
async def list_rebalance_plans(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> list[RebalancePlanOut]:
    plans = await db.scalars(
        select(RebalancePlan)
        .where(RebalancePlan.scope == user.scope)
        .order_by(RebalancePlan.created_at.desc(), RebalancePlan.id)
    )
    return [await _plan_out(db, p) for p in plans]


@router.get("/plans/{plan_id}", response_model=RebalancePlanOut)
async def get_rebalance_plan(
    plan_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> RebalancePlanOut:
    p = await db.scalar(
        select(RebalancePlan).where(RebalancePlan.scope == user.scope, RebalancePlan.id == plan_id)
    )
    if not p:
        raise HTTPException(404, {"error": "PLAN_NOT_FOUND"})
    return await _plan_out(db, p)


@router.post("/plans/{plan_id}/authorize", response_model=dict)
async def authorize_rebalance(plan_id: str, user: User = Depends(require_auth)) -> None:
    raise HTTPException(503, {"error": "BASKET_AUTHORIZATION_UNAVAILABLE"})


@router.post("/plans/{plan_id}/observe-manual", response_model=PlanReceiptOut)
async def record_manual_evidence(plan_id: str, user: User = Depends(require_auth)) -> None:
    raise HTTPException(503, {"error": "INDEPENDENT_STATEMENT_MATCHING_UNAVAILABLE"})


@router.get("/plans/{plan_id}/receipt", response_model=PlanReceiptOut)
async def get_wealth_receipt(
    plan_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> PlanReceiptOut:
    r = await db.scalar(
        select(PlanReceipt)
        .join(RebalancePlan)
        .where(
            PlanReceipt.plan_id == plan_id,
            RebalancePlan.scope == user.scope,
        )
        .order_by(PlanReceipt.recorded_at.desc(), PlanReceipt.id.desc())
        .limit(1)
    )
    if not r:
        raise HTTPException(404, {"error": "RECEIPT_NOT_FOUND"})
    if r.status == "STATEMENT_SUPPORTED":
        # Legacy rows can carry this status from a caller-supplied reference alone.
        raise HTTPException(503, {"error": "INDEPENDENT_STATEMENT_MATCHING_UNAVAILABLE"})
    return PlanReceiptOut.model_validate(r, from_attributes=True)
