from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.strategy import DeskScan, ScanRun, Signal, Strategy
from app.services import activations
from app.services import ranked_opening as ranked
from app.services import session_scan as scanner
from app.services import strategy_catalog as catalog
from app.services.account_service import require_account
from app.services.desk_commands import IntentKey, run_command

router = APIRouter(prefix="/trading", tags=["trading"])


@router.get("/accounts/{account_id}/ranked-openings", operation_id="readRankedOpenings")
async def read_ranked(
    account_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
):
    from app.models.momentum_worker import MomentumRunPosition as Pos
    from app.models.ranked_opening import RankedOpening

    await require_account(db, account_id, user.scope)
    openings = (
        await db.scalars(
            select(RankedOpening)
            .where(RankedOpening.scope == user.scope, RankedOpening.account_id == account_id)
            .order_by(RankedOpening.session.desc())
            .limit(30)
        )
    ).all()
    positions = (
        await db.scalars(
            select(Pos)
            .where(Pos.scope == user.scope, Pos.account_id == account_id)
            .order_by(Pos.terms["plan"]["entryAt"].as_string().desc(), Pos.id)
            .limit(150)
        )
    ).all()
    return dict(
        openings=[ranked.view(g) for g in openings if g.body["owner"] == user.id],
        trades=[
            dict(
                tradeId=p.id,
                authorizationId=p.terms.get("grant"),
                signalId=p.terms["plan"]["signal"],
                symbol=p.terms["plan"]["symbol"],
                plannedUnits=p.terms["plan"]["units"],
                stop=p.terms["plan"]["stop"],
                target=p.terms["plan"]["target"],
                state=p.state,
                observation=p.observation,
            )
            for p in positions
        ],
    )


@router.put("/accounts/{account_id}/strategy", operation_id="setAccountStrategy")
async def set_strategy(
    account_id: str,
    body: activations.Change,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    if body.enabled and body.strategyVersion not in catalog.registry():
        raise HTTPException(409, {"error": "STRATEGY_RETIRED"})
    return await run_command(
        db,
        user,
        "setAccountStrategy",
        account_id,
        key,
        body.model_dump(mode="json"),
        lambda: activations.change(db, user, account_id, body),
    )


@router.get("/accounts/{account_id}/strategy", operation_id="getAccountStrategy")
async def get_strategy(
    account_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
):
    await require_account(db, account_id, user.scope)
    a = await activations.selected(db, user, account_id)
    if not a:
        return {"activation": None, "runs": []}
    from app.models.strategy import ActivationRun

    rows = (
        await db.scalars(
            activations.history(a)
            .order_by(ActivationRun.session.desc(), ActivationRun.revision.desc())
            .limit(30)
        )
    ).all()
    return dict(
        activation=activations.view(a),
        runs=[
            dict(runId=r.id, session=r.session, observedAt=r.observed, scanId=r.scan_id, **r.result)
            for r in rows
        ],
    )


@router.get("/watchlist", operation_id="listStrategyWatchlist")
async def list_strategy_watchlist(
    accountId: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
    cursor: str | None = None,
    scanId: str | None = None,
):
    await require_account(db, accountId, user.scope)
    activation = await activations.selected(db, user, accountId)
    if activation:
        if scanId:
            raise HTTPException(400, {"error": "ACCOUNT_WATCHLIST_IS_SCHEDULED"})
        return await activations.watchlist(db, activation, cursor)
    if not scanId:
        raise HTTPException(409, {"error": "SELECT_ACCOUNT_STRATEGY"})
    batch = await db.scalar(
        scanner.scoped(user.scope)
        .where(DeskScan.id == scanId)
        .order_by(DeskScan.session.desc(), DeskScan.created.desc(), DeskScan.id.desc())
        .limit(1)
    )
    if batch:
        from app.services.strategy_output import page

        return await page(
            db,
            account_id=accountId,
            mode=batch.mode,
            version=batch.result["strategyVersion"],
            batch=batch,
            cursor=cursor,
        )
    latest = await db.scalar(
        select(ScanRun)
        .where(ScanRun.scope == user.scope, ScanRun.id == scanId)
        .order_by(ScanRun.started_at.desc(), ScanRun.id.desc())
        .limit(1)
    )
    if latest is None:
        raise HTTPException(404, {"error": "SCAN_NOT_FOUND"})
    if latest.stale or latest.status != "COMPLETED" or not latest.completed_at:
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
    signals = sorted(signals, key=lambda s: s.id)
    if cursor is not None:
        if cursor not in {s.id for s in signals}:
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        signals = [s for s in signals if s.id > cursor]
    strategy = await db.get(Strategy, latest.strategy_id)
    return dict(
        scanStatus="COMPLETE",
        observedAt=latest.completed_at,
        lastSuccessfulScanAt=latest.completed_at,
        accountId=accountId,
        mode=settings.TRADING_MODE.value,
        strategyVersion=strategy.version,
        strategyResult=dict(
            source="LEGACY",
            issuerCoverage=None,
            outcome="MATCHES" if latest.candidate_count else "NO_MATCHES",
            session=None,
            itemsScanId=latest.id,
            itemsSession=None,
            evaluated=None,
            matched=latest.candidate_count,
            reasonCodes=["LEGACY_SCAN"],
            message="Historical scan. Detailed strategy evidence is unavailable.",
        ),
        nextCursor=signals[99].id if len(signals) > 100 else None,
        items=[
            dict(
                signalId=s.id,
                evidence=None,
                instrumentId=s.instrument_id,
                symbol=s.display_ticker,
                previousStage=None,
                stage="MATCHED" if s.eligibility_status == "ELIGIBLE" else "CONFIRMING",
                eligibility="RESEARCH_ONLY"
                if strategy.status == "RESEARCH_ONLY"
                else "INDETERMINATE",
                reasonCodes=[s.eligibility_status, "ACCOUNT_ELIGIBILITY_UNVERIFIED"],
                orderStatus="UNKNOWN",
                ticketId=None,
                orderId=None,
                positionId=None,
            )
            for s in signals[:100]
        ],
    )


@router.get("/watchlist/{signal_id}/evidence", operation_id="getSignalEvidence")
async def get_signal_evidence(
    signal_id: str,
    accountId: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    await require_account(db, accountId, user.scope)
    return await scanner.find_evidence(db, user, signal_id)


@router.get("/scans", operation_id="listScanRuns")
async def list_scan_runs(
    cursor: str | None = None,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import tuple_

    q = scanner.scoped(user.scope)
    if cursor is not None:
        tail = await db.scalar(q.where(DeskScan.id == cursor))
        if tail is None:
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        q = q.where(tuple_(DeskScan.created, DeskScan.id) < tuple_(tail.created, tail.id))
    rows = (
        await db.scalars(q.order_by(DeskScan.created.desc(), DeskScan.id.desc()).limit(101))
    ).all()
    return dict(
        items=[row.result for row in rows[:100]],
        nextCursor=rows[99].id if len(rows) > 100 else None,
    )


@router.post("/scans", operation_id="requestScan", status_code=202)
async def request_scan(
    body: scanner.ScanRequest,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    return await run_command(
        db,
        user,
        "requestScan",
        body.strategyVersion,
        key,
        body.model_dump(mode="json"),
        lambda: scanner.scan(db, user, body),
    )
