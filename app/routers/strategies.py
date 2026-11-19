from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.strategy import ScanRun, Strategy
from app.schemas.research import BacktestOut, ResearchReportOut, StrategyOut

router = APIRouter(tags=["strategies"])


@router.get("/strategies", response_model=list[StrategyOut])
async def list_strategies(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> list[StrategyOut]:
    result = await db.execute(
        select(Strategy)
        .where(Strategy.id.in_(select(ScanRun.strategy_id).where(ScanRun.scope == user.scope)))
        .order_by(Strategy.created_at.desc())
    )
    return [StrategyOut.model_validate(s, from_attributes=True) for s in result.scalars()]


@router.get("/strategies/{strategy_id}", response_model=StrategyOut)
async def get_strategy(
    strategy_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> StrategyOut:
    result = await db.execute(
        select(Strategy).where(
            Strategy.id == strategy_id,
            Strategy.id.in_(select(ScanRun.strategy_id).where(ScanRun.scope == user.scope)),
        )
    )
    s = result.scalar_one_or_none()
    if not s:
        raise HTTPException(404, {"error": "STRATEGY_NOT_FOUND"})
    return StrategyOut.model_validate(s, from_attributes=True)


@router.post("/strategies/{strategy_id}/backtests", response_model=BacktestOut, status_code=202)
async def request_backtest(
    strategy_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> BacktestOut:
    raise HTTPException(503, {"error": "QUALIFIED_BACKTEST_RUNNER_UNAVAILABLE"})


@router.get("/backtests/{backtest_id}", response_model=BacktestOut)
async def get_backtest(
    backtest_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> BacktestOut:
    raise HTTPException(503, {"error": "SCOPED_BACKTEST_RECORDS_UNAVAILABLE"})


@router.get("/strategies/{strategy_id}/reports", response_model=list[ResearchReportOut])
async def list_research_reports(
    strategy_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> list[ResearchReportOut]:
    raise HTTPException(503, {"error": "SCOPED_RESEARCH_REPORTS_UNAVAILABLE"})


@router.get("/research-reports/{report_id}", response_model=ResearchReportOut)
async def get_evidence_report(
    report_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> ResearchReportOut:
    raise HTTPException(503, {"error": "SCOPED_RESEARCH_REPORTS_UNAVAILABLE"})
