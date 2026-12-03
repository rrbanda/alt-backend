"""Scoped employer-plan reads and evidence-limited comparison commands."""

from datetime import UTC, datetime
from typing import Annotated, Literal, NoReturn
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.account import Account
from app.models.activity import ActivityEvent
from app.models.book_snapshot import BookSnapshot
from app.models.employer_plan import EmployerPlan, ParticipantDecision, PlanComparison
from app.schemas.employer_plan import (
    ComparisonRequest,
    ElectionOut,
    FundItemOut,
    PlanComparisonOut,
    PlanElectionsOut,
    PlanMenuOut,
)
from app.services import employer_plan_service as service
from app.services import statement_intake as intake
from app.services.audit import append_audit_event
from app.services.desk_commands import IntentKey, run_command

router = APIRouter(tags=["employer_plans"])
Owner = Annotated[User, Depends(require_auth)]
DB = Annotated[AsyncSession, Depends(get_db, scope="function")]


class Selection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expectedRevision: int = Field(ge=1)
    option: Literal["KEEP", "CORRECT_NOW", "CATCH_UP", "FUTURE_ONLY"]


def missing() -> NoReturn:
    raise HTTPException(404, {"error": "NOT_FOUND", "message": "Resource not found."})


@router.get("/employer-plans/{plan_id}/menu", operation_id="getPlanMenu")
async def get_plan_menu(plan_id: str, user: Owner, db: DB) -> PlanMenuOut:
    try:
        funds = await service.get_plan_menu(db, user.scope, plan_id)
    except service.NotFound:
        missing()
    if not funds:
        raise HTTPException(503, {"error": "PLAN_MENU_EVIDENCE_REQUIRED"})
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


@router.post("/employer-plans/{plan_id}/imports", operation_id="stagePlanImport", status_code=201)
async def stage_plan_import(
    plan_id: str, user: Owner, db: DB, body: intake.PlanImport, key: IntentKey
):
    try:
        plan = await service.require_plan(db, user.scope, plan_id)
    except service.NotFound:
        missing()
    return await run_command(
        db,
        user,
        "stagePlanImport",
        plan_id,
        key,
        body.model_dump(mode="json"),
        lambda: intake.preview(db, user, plan, body),
    )


@router.post(
    "/plan-imports/{import_id}/confirm", operation_id="confirmPlanImport", response_model=None
)
async def confirm_plan_import(
    import_id: str, user: Owner, db: DB, body: intake.Confirm, key: IntentKey
):
    return await run_command(
        db,
        user,
        "confirmPlanImport",
        import_id,
        key,
        body.model_dump(),
        lambda: intake.confirm(db, user, import_id, body.expectedRevision),
    )


@router.post(
    "/employer-plans/{plan_id}/comparisons",
    status_code=201,
    operation_id="comparePlanPaths",
    response_model_exclude={"currentUsd", "targetUsd", "differenceUsd"},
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
    status_code=201,
    response_model=None,
)
async def select_manual_path(
    comparison_id: str, user: Owner, db: DB, body: Selection, key: IntentKey
):
    existing = await db.scalar(
        select(PlanComparison)
        .join(EmployerPlan)
        .join(Account)
        .where(
            PlanComparison.id == comparison_id,
            EmployerPlan.scope == user.scope,
            Account.scope == user.scope,
            Account.type == "PLAN_401K",
            PlanComparison.actor == user.id,
        )
        .with_for_update(of=PlanComparison)
    )
    if not existing:
        missing()

    async def choose():
        current = await db.get(BookSnapshot, existing.result["snapshotId"], with_for_update=True)
        if (
            not current
            or current.superseded_by
            or body.expectedRevision != existing.result["revision"]
            or await db.scalar(
                select(ParticipantDecision.id).where(
                    ParticipantDecision.comparison_id == existing.id
                )
            )
        ):
            raise HTTPException(409, {"error": "SELECTION_CONFLICT"})
        if body.option != "KEEP" or not any(
            o["option"] == "KEEP" and o["feasible"] for o in existing.result["options"]
        ):
            raise HTTPException(409, {"error": "NO_QUALIFIED_OPTION"})
        decision = str(uuid4())
        receipt = dict(
            decisionId=decision,
            revision=1,
            observedAt=datetime.now(UTC).isoformat(),
            mode=settings.TRADING_MODE.value,
            channel="MANUAL",
            evidenceKind="USER_ATTESTED",
            state="SCENARIO_ONLY",
            reasonCodes=["KEEP_SELECTED"],
            exchangeStatus="NOT_REQUESTED",
            electionStatus="NOT_OBSERVED",
            source=None,
            eligiblePayroll=None,
            investableTotalUsd=None,
            expectedUsd={},
            observedUsd={},
            batchComplete=False,
            allowedActions=[],
        )
        db.add(ParticipantDecision(id=decision, comparison_id=existing.id, receipt=receipt))
        db.add(
            ActivityEvent(
                id=str(uuid4()),
                scope=user.scope,
                account_id=current.account_id,
                reference_id=decision,
                event_type="KEEP_SELECTED",
                description="Chose to keep holdings and elections unchanged.",
            )
        )
        await append_audit_event(
            db,
            scope=user.scope,
            actor=user.id,
            event_type="KEEP_SELECTED",
            causal_refs=[existing.id, decision],
        )
        return dict(
            decisionId=decision,
            revision=1,
            instructions=["Keep current holdings and elections unchanged."],
        )

    return await run_command(
        db, user, "selectManualPlanPath", comparison_id, key, body.model_dump(), choose
    )


@router.post(
    "/plan-decisions/{decision_id}/evidence", operation_id="submitPlanEvidence", response_model=None
)
async def submit_plan_evidence(decision_id: str, user: Owner) -> NoReturn:
    missing()


@router.get(
    "/plan-decisions/{decision_id}/receipt", operation_id="getPlanReceipt", response_model=None
)
async def get_plan_receipt(decision_id: str, user: Owner, db: DB):
    r = await db.scalar(
        select(ParticipantDecision)
        .join(PlanComparison)
        .join(EmployerPlan)
        .join(Account)
        .where(
            ParticipantDecision.id == decision_id,
            PlanComparison.actor == user.id,
            EmployerPlan.scope == user.scope,
            Account.scope == user.scope,
        )
    )
    if r is None:
        missing()
    return r.receipt
