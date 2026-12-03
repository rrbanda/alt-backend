from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.rebalance import PlanReceipt, RebalancePlan, WealthDecision
from app.schemas.plan import PlanReceiptOut, RebalanceLegOut, RebalancePlanOut
from app.services import desk_household, plan_service
from app.services import wealth_decisions as wealth
from app.services.desk_commands import IntentKey, run_command

router = APIRouter(prefix="/household", tags=["household"])


@router.get("/mandate", operation_id="getMandate")
async def get_mandate(user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)):
    mandate = await plan_service.get_latest_mandate(db, user.scope)
    if not mandate:
        raise HTTPException(404, {"error": "MANDATE_NOT_FOUND"})
    return desk_household.view(mandate)


@router.post("/mandates", operation_id="saveMandate", status_code=201)
async def save_mandate(
    body: desk_household.Terms,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    return await run_command(
        db,
        user,
        "saveMandate",
        "",
        key,
        body.model_dump(),
        lambda: desk_household.save(db, user, body),
    )


@router.get("", operation_id="getHousehold")
async def get_household(user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)):
    return await desk_household.household(db, user.scope)


@router.get("/history", response_model=list)
async def list_allocations(user: User = Depends(require_auth)) -> None:
    raise HTTPException(503, {"error": "HISTORICAL_ALLOCATION_OBSERVATIONS_UNAVAILABLE"})


@router.post("/plans", operation_id="proposeRebalance", status_code=201)
async def propose_rebalance(
    body: wealth.Request,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    return await run_command(
        db,
        user,
        "proposeRebalance",
        body.mandateId,
        key,
        body.model_dump(),
        lambda: wealth.compare(db, user, body),
    )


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


@router.get("/plans", operation_id="listRebalancePlans")
async def list_rebalance_plans(
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
    cursor: str | None = None,
):
    q = wealth.scoped(user)
    if cursor is not None:
        if not await db.scalar(q.where(WealthDecision.id == cursor)):
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        q = q.where(WealthDecision.id > cursor)
    rows = (await db.scalars(q.order_by(WealthDecision.id).limit(101))).all()
    return dict(
        items=[r.record["plan"] for r in rows[:100]],
        nextCursor=rows[99].id if len(rows) > 100 else None,
    )


@router.get("/plans/{plan_id}", operation_id="getRebalancePlan")
async def get_rebalance_plan(
    plan_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
):
    return (await wealth.get(db, user, plan_id))["plan"]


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
