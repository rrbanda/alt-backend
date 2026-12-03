from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.backtest import ResearchTrial
from app.services import historical_trials as trials
from app.services import strategy_catalog

router = APIRouter(tags=["strategies"])
Owner = Annotated[User, Depends(require_auth)]
DB = Annotated[AsyncSession, Depends(get_db)]


@router.get("/strategies", operation_id="listStrategies")
async def list_strategies(
    user: Owner, cursor: str | None = None, holdingHorizon: strategy_catalog.Horizon | None = None
):
    if cursor is not None:
        raise HTTPException(400, {"error": "INVALID_CURSOR"})
    return strategy_catalog.discover(holdingHorizon)


@router.get("/strategies/{strategy_id}", operation_id="getStrategy")
async def get_strategy(strategy_id: str, user: Owner):
    for item in strategy_catalog.versions():
        if strategy_id == item["strategyId"]:
            return item
    raise HTTPException(404, {"error": "STRATEGY_NOT_FOUND"})


@router.get("/backtests/{backtest_id}", operation_id="getBacktest")
async def get_backtest(backtest_id: str, user: Owner, db: DB):
    row = await db.scalar(trials.scoped(user).where(ResearchTrial.id == backtest_id))
    if row is None:
        raise HTTPException(404, {"error": "RUN_NOT_FOUND"})
    return trials.view(row)


@router.get("/strategies/{strategy_id}/reports", operation_id="listResearchReports")
async def list_research_reports(strategy_id: str, user: Owner, db: DB, cursor: str | None = None):
    version = next(
        (s["version"] for s in strategy_catalog.versions() if s["strategyId"] == strategy_id), None
    )
    if version is None:
        raise HTTPException(404, {"error": "STRATEGY_NOT_FOUND"})
    q = trials.scoped(user).where(
        ResearchTrial.state == "COMPLETE",
        ResearchTrial.terms["strategyVersion"].as_string() == version,
    )
    if cursor is not None:
        if not await db.scalar(q.where(ResearchTrial.id == cursor)):
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        q = q.where(ResearchTrial.id > cursor)
    rows = (await db.scalars(q.order_by(ResearchTrial.id).limit(101))).all()
    return dict(
        items=[r.report for r in rows[:100]], nextCursor=rows[99].id if len(rows) > 100 else None
    )


@router.get("/research-reports/{report_id}", operation_id="getEvidenceReport")
async def get_evidence_report(report_id: str, user: Owner, db: DB):
    row = await db.scalar(
        trials.scoped(user).where(ResearchTrial.id == report_id, ResearchTrial.state == "COMPLETE")
    )
    if not row:
        raise HTTPException(404, {"error": "REPORT_NOT_FOUND"})
    return row.report


@router.get("/backtests/{backtest_id}/trace", operation_id="getDevelopmentSimulationTrace")
async def get_trial_trace(backtest_id: str, user: Owner, db: DB):
    row = await db.scalar(
        trials.scoped(user).where(
            ResearchTrial.id == backtest_id, ResearchTrial.state == "COMPLETE"
        )
    )
    if not row or not row.trace:
        raise HTTPException(404, {"error": "TRIAL_TRACE_NOT_FOUND"})
    if (
        "registration" in row.terms
        or row.trace.get("evidenceKind") != "SYNTHETIC_NAUTILUS_SIMULATION"
    ):
        raise HTTPException(409, {"error": "READ_REGISTERED_WINDOW_REPORT"})
    return row.trace
