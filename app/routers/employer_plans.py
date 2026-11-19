"""Scoped employer-plan reads and evidence-limited comparison commands."""

from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.account import Account
from app.models.employer_plan import EmployerPlan, PlanComparison
from app.schemas.employer_plan import (
    ComparisonRequest,
    ElectionOut,
    FundItemOut,
    PlanComparisonOut,
    PlanElectionsOut,
    PlanMenuOut,
)
from app.services import employer_plan_service as service

router = APIRouter(tags=["employer_plans"])
Owner = Annotated[User, Depends(require_auth)]
DB = Annotated[AsyncSession, Depends(get_db)]


def missing() -> NoReturn:
    raise HTTPException(404, {"error": "NOT_FOUND", "message": "Resource not found."})


@router.get("/employer-plans/{plan_id}/menu", operation_id="getPlanMenu")
async def get_plan_menu(plan_id: str, user: Owner, db: DB) -> PlanMenuOut:
    try:
        funds = await service.get_plan_menu(db, user.scope, plan_id)
    except service.NotFound:
        missing()
    return PlanMenuOut(
        plan_id=plan_id, funds=[FundItemOut.model_validate(f, from_attributes=True) for f in funds]
    )


@router.get("/employer-plans/{plan_id}/elections", operation_id="getPlanElections")
async def get_plan_elections(plan_id: str, user: Owner, db: DB) -> PlanElectionsOut:
    try:
        elections = await service.get_elections(db, user.scope, plan_id)
    except service.NotFound:
        missing()
    return PlanElectionsOut(
        plan_id=plan_id,
        elections=[ElectionOut.model_validate(e, from_attributes=True) for e in elections],
    )


@router.post(
    "/employer-plans/{plan_id}/imports", operation_id="stagePlanImport", response_model=None
)
async def stage_plan_import(plan_id: str, user: Owner, db: DB) -> NoReturn:
    try:
        await service.require_plan(db, user.scope, plan_id)
    except service.NotFound:
        missing()
    raise HTTPException(
        503,
        {"error": "IMPORT_UNAVAILABLE", "message": "Plan holdings evidence intake is unavailable."},
    )


@router.post(
    "/plan-imports/{import_id}/confirm", operation_id="confirmPlanImport", response_model=None
)
async def confirm_plan_import(import_id: str, user: Owner) -> NoReturn:
    # No plan holdings import is staged by this release.
    missing()


@router.post(
    "/employer-plans/{plan_id}/comparisons", status_code=201, operation_id="comparePlanPaths"
)
async def compare_plan_paths(
    plan_id: str,
    body: ComparisonRequest,
    user: Owner,
    db: DB,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> PlanComparisonOut:
    try:
        return await service.compare_plan_paths(db, user.scope, user.id, plan_id, key, body)
    except service.NotFound:
        missing()
    except service.EvidenceConflict as exc:
        raise HTTPException(409, {"error": "COMPARISON_CONFLICT", "message": str(exc)}) from exc


@router.post(
    "/plan-comparisons/{comparison_id}/select",
    operation_id="selectManualPlanPath",
    response_model=None,
)
async def select_manual_path(comparison_id: str, user: Owner, db: DB) -> NoReturn:
    existing = await db.scalar(
        select(PlanComparison.id)
        .join(EmployerPlan)
        .join(Account)
        .where(
            PlanComparison.id == comparison_id,
            EmployerPlan.scope == user.scope,
            Account.scope == user.scope,
            Account.type == "PLAN_401K",
            PlanComparison.actor == user.id,
        )
    )
    if not existing:
        missing()
    raise HTTPException(
        409,
        {
            "error": "NO_QUALIFIED_OPTION",
            "message": "Balance comparison has no selectable instruction.",
        },
    )


@router.post(
    "/plan-decisions/{decision_id}/evidence", operation_id="submitPlanEvidence", response_model=None
)
async def submit_plan_evidence(decision_id: str, user: Owner) -> NoReturn:
    missing()


@router.get(
    "/plan-decisions/{decision_id}/receipt", operation_id="getPlanReceipt", response_model=None
)
async def get_plan_receipt(decision_id: str, user: Owner) -> NoReturn:
    # Payroll batches alone do not establish a plan decision.
    missing()
