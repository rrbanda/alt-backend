from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.strategy import DeskScan, ScanRun, Signal, Strategy
from app.schemas.tickets import PrepareTicketIn, TicketResponse
from app.services import session_scan as scanner
from app.services import ticket_service as service_tickets
from app.services.account_service import require_account
from app.services.desk_commands import IntentKey, run_command

router = APIRouter(prefix="/trading", tags=["trading"])


@router.get("/watchlist", operation_id="listStrategyWatchlist")
async def list_strategy_watchlist(
    accountId: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
    cursor: str | None = None,
):
    await require_account(db, accountId, user.scope)
    batch = await db.scalar(
        scanner.scoped(user.scope)
        .order_by(DeskScan.session.desc(), DeskScan.created.desc(), DeskScan.id.desc())
        .limit(1)
    )
    if batch:
        items = batch.selections
        if cursor is not None:
            keys = [s["signalId"] for s in items]
            if cursor not in keys:
                raise HTTPException(400, {"error": "INVALID_CURSOR"})
            items = items[keys.index(cursor) + 1 :]
        return dict(
            scanStatus="COMPLETE" if batch.result["coverage"] == "COMPLETE" else "PARTIAL",
            observedAt=batch.created,
            lastSuccessfulScanAt=batch.created if batch.result["coverage"] == "COMPLETE" else None,
            mode=batch.mode,
            accountId=accountId,
            strategyVersion=batch.result["strategyVersion"],
            items=items[:100],
            nextCursor=items[99]["signalId"] if len(items) > 100 else None,
        )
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
        nextCursor=signals[99].id if len(signals) > 100 else None,
        items=[
            dict(
                signalId=s.id,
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


@router.post("/watchlist/{signal_id}/tickets", operation_id="prepareTicket", status_code=201)
async def prepare_ticket(
    signal_id: str,
    body: "PrepareTicketIn",
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> "TicketResponse":
    from datetime import UTC, datetime, timedelta

    from app.models.risk import RiskSnapshot
    from app.services import funded_issuer

    await require_account(db, body.account_id, user.scope)
    await scanner.find_evidence(db, user, signal_id)

    if body.signal_revision != 1:
        raise HTTPException(409, {"error": "SIGNAL_REVISION_CONFLICT"})

    # Fetch the most recent verified RiskSnapshot for this account
    risk = await db.scalar(
        select(RiskSnapshot)
        .where(
            RiskSnapshot.scope == user.scope,
            RiskSnapshot.funded_account_id == body.account_id,
            RiskSnapshot.funding_evidence_ref.is_not(None),
        )
        .order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc())
        .limit(1)
    )
    if not risk:
        raise HTTPException(503, {"error": "VERIFIED_FUNDED_CAPACITY_REQUIRED",
                                  "message": "Sync the account via POST /accounts/{id}/sync first."})

    now = datetime.now(UTC)
    observed_at = body.quote_observed_at.astimezone(UTC)
    expires_at = observed_at + timedelta(seconds=59)

    quote = funded_issuer.Quote(
        instrument_id=signal_id,  # resolved by funded_issuer from the Signal row
        observed_at=observed_at,
        session_open=body.session_open_at.astimezone(UTC),
        session_close=body.session_close_at.astimezone(UTC),
        opening_price=body.opening_price_usd,
        bid=body.bid_usd,
        ask=body.ask_usd,
        source_ref=body.quote_source_ref,
    )

    async def _issue():
        ticket = await funded_issuer.issue(
            db,
            user,
            signal_id=signal_id,
            account_id=body.account_id,
            risk_id=risk.id,
            sector=body.sector,
            fee=body.estimated_round_trip_fee_usd,
            observed_at=observed_at,
            expires_at=expires_at,
            policy_id=settings.TRADING_MODE.value + "-v1",
            quote=quote,
        )
        legs = await service_tickets.get_ticket_legs(db, ticket.id, user.scope)
        view = service_tickets.view(ticket, legs)
        return TicketResponse.from_ticket(view, account_id=body.account_id).model_dump(by_alias=True)

    return await run_command(db, user, "prepareTicket", signal_id, key, body.model_dump(mode="json"), _issue)
