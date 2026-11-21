"""AR-002: resolve a watchlist ID within the selected account; reserve, never submit."""

from datetime import UTC, datetime
from decimal import localcontext

from sqlalchemy import select
from app.models.opening import OpeningJob, OpeningPreflight
from app.models.risk import Reservation
from app.models.strategy import ActivationRun
from app.research import sec_yoy
from app.services import (
    activations,
    opening_jobs,
    sec_qualification,
    session_scan,
    strategy_agent,
    ticket_service as ts,
)


async def prepare(db, user, account_id, sid):
    a = await activations.selected(db, user, account_id)
    if a and a.version in strategy_agent.MINUTE_VERSIONS:
        run = await db.scalar(strategy_agent.run_query(a).limit(1))
        if run:
            rows, _, _ = await strategy_agent.project(db, a, run, datetime.now(UTC))
            match = next((x for x in rows if x["signalId"] == sid), None)
            if match:
                if (
                    a.version == strategy_agent.day_breakout.VERSION
                    and a.active
                    and match["isCurrent"]
                    and match["stage"] == "MATCHED"
                ):
                    from app.services.day_review import prepare as prepare_day

                    return await prepare_day(db, user, account_id, sid)
                ts.deny(
                    "ACTIVATION_PAUSED"
                    if not a.active
                    else "SIGNAL_EXPIRED"
                    if not match["isCurrent"]
                    else "DAY_EXECUTION_RELEASE_REQUIRED"
                    if a.version == strategy_agent.day_breakout.VERSION
                    else "STRATEGY_NOT_PAPER_ELIGIBLE"
                )
        ts.deny("SIGNAL_NOT_FOUND", 404)
    if not a or a.version not in {sec_yoy.VERSION, sec_yoy.BASIC_VERSION}:
        await session_scan.find_evidence(db, user, sid)
        ts.deny("STRATEGY_NOT_PAPER_ELIGIBLE")
    if not a.active:
        ts.deny("ACTIVATION_PAUSED")
    # Same job/lock as the scheduled consumer, never a new order lane.
    j = await db.scalar(
        select(OpeningJob)
        .join(ActivationRun, ActivationRun.id == OpeningJob.run_id)
        .where(
            OpeningJob.scope == user.scope,
            OpeningJob.signal == sid,
            ActivationRun.activation_id == a.id,
            ActivationRun.version == a.version,
            ActivationRun.revision == a.revision,
        )
        .order_by(ActivationRun.session.desc())
        .limit(1)
        .with_for_update(of=OpeningJob)
    )
    if not j:
        ts.deny("SCOPED_SCHEDULED_SIGNAL_REQUIRED", 404)
    await sec_qualification.require(db, user.scope, a.version)
    if (a.requested_limits or {}).get("entryApproval") != "OWNER_REVIEW":
        ts.deny("OWNER_REVIEW_GRANT_REQUIRED")
    if j.state == "QUEUED":
        now = datetime.now(UTC)
        if not j.due <= now < j.deadline:
            ts.deny("OUTSIDE_OPENING_WINDOW")
        if not await db.get(OpeningPreflight, j.id):
            ts.deny("OPENING_PREFLIGHT_UNAVAILABLE")
        await opening_jobs.fund_job(db, j, now)
    if j.state != "TICKET_REVIEWABLE" or not j.ticket_id:
        ts.deny(j.reason or "TICKET_NOT_REVIEWABLE")
    return await existing_terms(db, user, account_id, sid, j)


async def existing_terms(db, user, account_id, sid, j):
    """Read and validate only the ticket already reserved for this opening job."""
    t = await ts.get_ticket(db, j.ticket_id, user.scope, lock=True)
    legs = await ts.get_ticket_legs(db, t.id, user.scope, lock=True)
    preflight = await db.get(OpeningPreflight, j.id)
    if (
        not preflight
        or j.scope != user.scope
        or j.signal != sid
        or t.signal_id != preflight.signal_id
        or t.risk_snapshot_id != preflight.risk_id
        or t.instrument_id != preflight.terms.get("assetId")
        or preflight.terms.get("accountId") != account_id
    ):
        ts.deny("OPENING_PREFLIGHT_BINDING_MISMATCH")
    if len(legs) != 1 or legs[0].account_id != account_id:
        ts.deny("TICKET_ACCOUNT_BINDING_CHANGED")
    return await review_terms(db, user, account_id, sid, t)


async def review_terms(db, user, account_id, sid, t):
    legs = await ts.get_ticket_legs(db, t.id, user.scope, lock=True)
    if len(legs) != 1 or legs[0].account_id != account_id:
        ts.deny("TICKET_ACCOUNT_BINDING_CHANGED")
    if t.status == "EXPIRED":
        ts.deny("TICKET_OR_EVIDENCE_EXPIRED")
    if t.channel or t.status != "OPEN":
        ts.deny("TICKET_ALREADY_CLOSED")
    if not t.expires_at or datetime.now(UTC) >= t.expires_at:
        ts.deny("TICKET_OR_EVIDENCE_EXPIRED")
    manifest = await ts.checked_manifest(db, t, legs)
    await ts.checked_dispatch_manifest(db, t, legs)
    r = await db.scalar(
        select(Reservation).where(Reservation.ticket_id == t.id, Reservation.status == "ACTIVE")
    )
    if not r or r.fee_usd is None:
        ts.deny("EVIDENCE_OR_RESERVATION_CHANGED")
    with localcontext() as ctx:
        ctx.prec = 90
        max_cost = ts._decimal(r.reserved_usd + r.fee_usd)
    return dict(
        ticketId=t.id,
        revision=t.revision,
        accountId=account_id,
        signalId=sid,
        instrumentId=t.instrument_id,
        symbol=t.display_ticker,
        strategyVersion=t.strategy_version,
        state="REVIEWABLE",
        units=ts._decimal(legs[0].quantity),
        limitUsd=ts._decimal(t.bound_price),
        stopUsd=ts._decimal(t.stop_price),
        maxCostUsd=max_cost,
        expiresAt=t.expires_at.isoformat(),
        manifestDigest=t.manifest_digest,
        canonicalManifest=manifest.decode(),
        allowedActions=["APPROVE", "SKIP"],
    )
