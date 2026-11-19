from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.strategy import ScanRun, Signal
from app.schemas.research import ScanRunOut, SignalOut

router = APIRouter(prefix="/trading", tags=["trading"])


@router.get("/watchlist", response_model=list[SignalOut])
async def list_strategy_watchlist(
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[SignalOut]:
    latest = await db.scalar(
        select(ScanRun)
        .where(ScanRun.scope == user.scope)
        .order_by(ScanRun.started_at.desc(), ScanRun.id.desc())
        .limit(1)
    )
    if latest is None or latest.stale or latest.status != "COMPLETED" or not latest.completed_at:
        raise HTTPException(503, {"error": "COMPLETE_CURRENT_SCAN_REQUIRED"})
    result = await db.execute(
        select(Signal)
        .join(ScanRun, Signal.scan_run_id == ScanRun.id)
        .where(ScanRun.scope == user.scope, ScanRun.id == latest.id)
        .order_by(Signal.eligibility_status)
    )
    signals = result.scalars().all()
    if len(signals) != latest.candidate_count:
        raise HTTPException(503, {"error": "SCAN_RESULT_COUNT_MISMATCH"})
    return [SignalOut.model_validate(s, from_attributes=True) for s in signals]


@router.get("/watchlist/{signal_id}/evidence", response_model=dict)
async def get_signal_evidence(
    signal_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> None:
    signal = await db.scalar(
        select(Signal.id)
        .join(ScanRun)
        .where(
            Signal.id == signal_id,
            ScanRun.scope == user.scope,
        )
    )
    if signal is None:
        raise HTTPException(404, {"error": "SIGNAL_NOT_FOUND"})
    raise HTTPException(503, {"error": "SOURCE_LINKED_SIGNAL_EVIDENCE_UNAVAILABLE"})


@router.get("/scans", response_model=list[ScanRunOut])
async def list_scan_runs(
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[ScanRunOut]:
    result = await db.execute(
        select(ScanRun)
        .where(ScanRun.scope == user.scope)
        .order_by(ScanRun.started_at.desc())
        .limit(20)
    )
    runs = result.scalars().all()
    return [
        ScanRunOut(
            id=r.id,
            strategy_id=r.strategy_id,
            scope=r.scope,
            started_at=r.started_at,
            completed_at=r.completed_at,
            status=r.status,  # type: ignore[arg-type]
            candidate_count=r.candidate_count,
            stale=r.stale,
        )
        for r in runs
    ]


@router.post("/scans", response_model=ScanRunOut, status_code=202)
async def request_scan(
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> ScanRunOut:
    raise HTTPException(503, {"error": "QUALIFIED_SCAN_RUNNER_UNAVAILABLE"})


@router.post("/watchlist/{signal_id}/tickets", response_model=dict, status_code=201)
async def prepare_ticket(
    signal_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> None:
    raise HTTPException(503, {"error": "QUALIFIED_TICKET_PREPARATION_UNAVAILABLE"})
