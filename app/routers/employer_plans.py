from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.schemas.employer_plan import (
    PaycheckBatchOut, PaycheckLineOut, PlanElectionsOut, PlanImportIn, PlanMenuOut, FundItemOut, ElectionOut,
)
from app.services import employer_plan_service

router = APIRouter(tags=["employer_plans"])


@router.get("/employer-plans/{plan_id}/menu", response_model=PlanMenuOut)
async def get_plan_menu(plan_id: str, user: User = Depends(require_auth),
                         db: AsyncSession = Depends(get_db)) -> PlanMenuOut:
    funds = await employer_plan_service.get_plan_menu(db, plan_id)
    return PlanMenuOut(plan_id=plan_id, funds=[
        FundItemOut(fund_id=f.fund_id, display_name=f.display_name,
                    asset_class=f.asset_class, min_increment=f.min_increment)
        for f in funds
    ])


@router.get("/employer-plans/{plan_id}/elections", response_model=PlanElectionsOut)
async def get_plan_elections(plan_id: str, user: User = Depends(require_auth),
                              db: AsyncSession = Depends(get_db)) -> PlanElectionsOut:
    elections = await employer_plan_service.get_elections(db, plan_id)
    return PlanElectionsOut(plan_id=plan_id, elections=[
        ElectionOut(participant_type=e.participant_type,  # type: ignore[arg-type]
                    fund_id=e.fund_id, fraction=e.fraction, effective_date=e.effective_date)
        for e in elections
    ])


@router.post("/employer-plans/{plan_id}/imports", response_model=PaycheckBatchOut, status_code=201)
async def stage_plan_import(plan_id: str, body: PlanImportIn,
                             user: User = Depends(require_auth),
                             db: AsyncSession = Depends(get_db)) -> PaycheckBatchOut:
    batch = await employer_plan_service.stage_plan_import(
        db, plan_id=plan_id, batch_ref=body.batch_ref,
        payroll_total=body.payroll_total, as_of_utc=body.as_of_utc,
    )
    return PaycheckBatchOut(id=batch.id, batch_ref=batch.batch_ref,
                            payroll_total=batch.payroll_total,
                            verdict=batch.verdict,  # type: ignore[arg-type]
                            as_of_utc=batch.as_of_utc, lines=[])


@router.post("/plan-imports/{import_id}/confirm", response_model=dict)
async def confirm_plan_import(import_id: str, user: User = Depends(require_auth),
                               db: AsyncSession = Depends(get_db)) -> dict:
    return {"import_id": import_id, "status": "CONFIRMED"}


@router.get("/employer-plans/{plan_id}/comparisons", response_model=list)
async def compare_plan_paths(plan_id: str, user: User = Depends(require_auth),
                              db: AsyncSession = Depends(get_db)) -> list:
    return []


@router.post("/plan-comparisons/{comparison_id}/select", response_model=dict)
async def select_manual_path(comparison_id: str, user: User = Depends(require_auth),
                              db: AsyncSession = Depends(get_db)) -> dict:
    return {"comparison_id": comparison_id, "status": "SELECTED"}


@router.post("/plan-decisions/{decision_id}/evidence", response_model=dict)
async def submit_plan_evidence(decision_id: str, user: User = Depends(require_auth),
                                db: AsyncSession = Depends(get_db)) -> dict:
    return {"decision_id": decision_id, "status": "STAGED"}


@router.get("/plan-decisions/{decision_id}/receipt", response_model=dict)
async def get_plan_receipt(decision_id: str, user: User = Depends(require_auth),
                            db: AsyncSession = Depends(get_db)) -> dict:
    return {"decision_id": decision_id, "status": "AWAITING_EVIDENCE"}
