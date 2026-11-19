from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.backtest import Backtest
from app.models.strategy import Strategy
from app.schemas.research import BacktestOut, BacktestRequestIn, ResearchReportOut, StrategyOut

router = APIRouter(tags=["strategies"])


@router.get("/strategies", response_model=list[StrategyOut])
async def list_strategies(user: User = Depends(require_auth),
                           db: AsyncSession = Depends(get_db)) -> list[StrategyOut]:
    result = await db.execute(select(Strategy).order_by(Strategy.created_at.desc()))
    return [StrategyOut(id=s.id, name=s.name, version=s.version, description=s.description,
                        status=s.status, created_at=s.created_at) for s in result.scalars().all()]  # type: ignore[arg-type]


@router.get("/strategies/{strategy_id}", response_model=StrategyOut)
async def get_strategy(strategy_id: str, user: User = Depends(require_auth),
                        db: AsyncSession = Depends(get_db)) -> StrategyOut:
    result = await db.execute(select(Strategy).where(Strategy.id == strategy_id))
    s = result.scalar_one_or_none()
    if not s:
        raise HTTPException(404, {"error": "STRATEGY_NOT_FOUND"})
    return StrategyOut(id=s.id, name=s.name, version=s.version, description=s.description,
                       status=s.status, created_at=s.created_at)  # type: ignore[arg-type]


@router.post("/strategies/{strategy_id}/backtests", response_model=BacktestOut, status_code=202)
async def request_backtest(strategy_id: str, body: BacktestRequestIn,
                            user: User = Depends(require_auth),
                            db: AsyncSession = Depends(get_db)) -> BacktestOut:
    import uuid
    from datetime import datetime, timezone
    bt = Backtest(
        id=str(uuid.uuid4()), strategy_id=strategy_id,
        dataset_hash=body.dataset_hash,
        date_range_start=body.date_range_start, date_range_end=body.date_range_end,
        status="PENDING", created_at=datetime.now(timezone.utc),
    )
    db.add(bt)
    await db.flush()
    return BacktestOut(id=bt.id, strategy_id=bt.strategy_id, dataset_hash=bt.dataset_hash,
                       date_range_start=bt.date_range_start, date_range_end=bt.date_range_end,
                       status=bt.status, created_at=bt.created_at)  # type: ignore[arg-type]


@router.get("/backtests/{backtest_id}", response_model=BacktestOut)
async def get_backtest(backtest_id: str, user: User = Depends(require_auth),
                        db: AsyncSession = Depends(get_db)) -> BacktestOut:
    result = await db.execute(select(Backtest).where(Backtest.id == backtest_id))
    bt = result.scalar_one_or_none()
    if not bt:
        raise HTTPException(404, {"error": "BACKTEST_NOT_FOUND"})
    return BacktestOut(id=bt.id, strategy_id=bt.strategy_id, dataset_hash=bt.dataset_hash,
                       date_range_start=bt.date_range_start, date_range_end=bt.date_range_end,
                       status=bt.status, gross_return=bt.gross_return, net_return=bt.net_return,
                       net_r=bt.net_r, report_id=bt.report_id, created_at=bt.created_at)  # type: ignore[arg-type]


@router.get("/strategies/{strategy_id}/reports", response_model=list[ResearchReportOut])
async def list_research_reports(strategy_id: str, user: User = Depends(require_auth),
                                 db: AsyncSession = Depends(get_db)) -> list[ResearchReportOut]:
    return []


@router.get("/research-reports/{report_id}", response_model=ResearchReportOut)
async def get_evidence_report(report_id: str, user: User = Depends(require_auth),
                               db: AsyncSession = Depends(get_db)) -> ResearchReportOut:
    raise HTTPException(404, {"error": "REPORT_NOT_FOUND"})
