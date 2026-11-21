"""AR-001/002/004: next-session, account-scoped opening decisions; no broker writes."""

from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.auth import User
from app.config import settings
from app.models.opening import OpeningJob, OpeningPreflight
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.research.decisions import digest
from app.research.sec_yoy import BASIC_VERSION, VERSION
from app.services import ticket_service as ts
from app.services.funded_issuer import Quote, issue, reserve_and_authorize
from app.services.grant_budget import GrantReference
from app.services.sec_sessions import entry_window


async def publish_preflight(
    db, job, activation, *, risk_id, sector, fee, policy_id, observed_at, expires_at, quote
):
    """Internal producer handoff. The gateway independently verifies the persisted
    risk, signal, book, grant, event and session before consuming this row."""
    from app.services.sec_handoff import funded_signal_id

    run = await db.get(ActivationRun, job.run_id)
    if (
        job.state != "QUEUED"
        or run.activation_id != activation.id
        or run.revision != activation.revision
        or activation.scope != job.scope
        or activation.mode != "PAPER"
        or not activation.signed_grant
    ):
        ts.deny("OPENING_PREFLIGHT_BINDING_MISMATCH")
    terms = dict(
        scope=job.scope,
        accountId=activation.account_id,
        assetId=quote.instrument_id,
        grantDigest=activation.signed_grant["digest"],
        revision=activation.revision,
        eventKey=job.event,
        policyId=policy_id,
        sector=sector,
        feeUsd=format(fee, "f"),
        openingPrice=format(quote.opening_price, "f"),
        quoteAt=quote.observed_at.isoformat(),
        quoteRef=quote.source_ref,
        bid=format(quote.bid, "f"),
        ask=format(quote.ask, "f"),
        observedAt=observed_at.isoformat(),
        expiresAt=expires_at.isoformat(),
    )
    db.add(
        OpeningPreflight(
            job_id=job.id,
            risk_id=risk_id,
            signal_id=funded_signal_id(run.scan_id, job.signal, quote.instrument_id, run.version),
            terms=terms,
        )
    )
    await db.flush()


async def enqueue(db, a, run, decision, now):
    """Same transaction as the scan receipt. Research rows retain their original vetoes."""
    due, close = entry_window(run.session)
    deadline = min(close, due + timedelta(seconds=60))
    from app.research.sec_basic_entry import window

    if run.version == BASIC_VERSION:
        due, deadline = window((due, close))
    job_id = digest([run.id, decision["signalId"]])
    queued = decision["state"] == "QUEUED" and now < deadline
    if decision["state"] == "QUEUED" and not queued:
        decision.update(state="BLOCKED", reasonCodes=["OPENING_WINDOW_MISSED"])
    await db.execute(
        insert(OpeningJob)
        .values(
            id=job_id,
            run_id=run.id,
            scope=a.scope,
            signal=decision["signalId"],
            event=decision["eventKey"],
            due=due,
            deadline=deadline,
            state="QUEUED" if queued else "BLOCKED",
            reason=None if queued else decision["reasonCodes"][0],
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    if run.version == BASIC_VERSION:
        from app.models.opening import BasicObservation

        await db.execute(
            insert(BasicObservation)
            .values(job_id=job_id)
            .on_conflict_do_nothing(index_elements=["job_id"])
        )


async def collect_and_publish(
    sessions, job_id, *, asset_id, primary, risk_id, sector, fee, policy_id, observed_at, expires_at
):
    """Private trusted producer callback. No provider calls inside DB transactions."""
    from datetime import UTC

    from app.brokers.opening_quote import read_opening
    from app.models.account import Account
    from app.services.activations import grant_state

    async with sessions() as db:
        job = await db.get(OpeningJob, job_id)
        if not job or job.scope != settings.gate_scope or job.state != "QUEUED":
            ts.deny("OPENING_SLOT_NOT_QUEUED")
        run = await db.get(ActivationRun, job.run_id)
        batch = await db.get(DeskScan, run.scan_id)
        a = await db.get(StrategyActivation, run.activation_id)
        if (
            a.scope != job.scope
            or a.actor != settings.OWNER_SUBJECT
            or a.revision != run.revision
            or grant_state(a, datetime.now(UTC)) != "QUALIFICATION_REQUIRED"
        ):
            ts.deny("ACTIVATION_CHANGED")
        account = await db.get(Account, a.account_id)
        if not account or account.scope != job.scope:
            ts.deny("FUNDED_ACCOUNT_UNAVAILABLE")
        selection = next(s for s in batch.selections if s["signalId"] == job.signal)
        symbol = selection["symbol"]
        window = entry_window(batch.session)
        ref = a.id
    try:
        quote = await read_opening(account, asset_id, symbol, primary, window)
    except HTTPException as e:
        # Preserve the observed broker veto instead of losing it to the generic
        # missing-proof timeout. Never overwrite another worker's funded result.
        if (
            isinstance(e.detail, dict)
            and e.detail.get("error") == "REALTIME_SIP_PERMISSION_REQUIRED"
        ):
            async with sessions.begin() as db:
                j = await db.get(OpeningJob, job_id, with_for_update=True)
                if (
                    j
                    and j.scope == settings.gate_scope
                    and j.state == "QUEUED"
                    and not await db.get(OpeningPreflight, job_id)
                ):
                    r = await db.get(ActivationRun, j.run_id, with_for_update=True)
                    reason = "REALTIME_SIP_PERMISSION_REQUIRED"
                    j.state = "BLOCKED"
                    j.reason = reason
                    r.result = r.result | dict(
                        orderDecisions=[
                            d | dict(state="BLOCKED", reasonCodes=[reason])
                            if (d["signalId"], d["eventKey"]) == (j.signal, j.event)
                            else d
                            for d in r.result["orderDecisions"]
                        ]
                    )
        raise
    async with sessions.begin() as db:
        job = await db.get(OpeningJob, job_id, with_for_update=True)
        a = await db.get(StrategyActivation, ref)
        await publish_preflight(
            db,
            job,
            a,
            risk_id=risk_id,
            sector=sector,
            fee=fee,
            policy_id=policy_id,
            observed_at=observed_at,
            expires_at=expires_at,
            quote=quote,
        )


async def consume_one(db, now, *, expired_only=False):
    """A trusted producer may publish an immutable preflight before the deadline.
    Any missing proof expires to a named veto. Never retry a committed authorization.
    """
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"test", "paper"}:
        raise RuntimeError("Isolated paper installation required")
    j = await db.scalar(
        select(OpeningJob)
        .outerjoin(OpeningPreflight, OpeningPreflight.job_id == OpeningJob.id)
        .where(
            OpeningJob.scope == settings.gate_scope,
            OpeningJob.state == "QUEUED",
            OpeningJob.due <= now,
            OpeningJob.deadline <= now if expired_only else True,
            (OpeningPreflight.job_id.is_not(None)) | (OpeningJob.deadline <= now),
        )
        .order_by(OpeningJob.due, OpeningJob.id)
        .limit(1)
        .with_for_update(of=OpeningJob, skip_locked=True)
    )
    if not j:
        return await expire_unclaimed_review(db, now)
    await fund_job(db, j, now)
    return True


async def expire_unclaimed_review(db, now):
    from app.models.ticket import Ticket, TicketClaim
    from app.models.risk import Reservation
    from app.services.audit import append_audit_event
    from app.models.day_review import FundingDelivery

    t = await db.scalar(
        select(Ticket)
        .where(
            select(OpeningJob.id)
            .where(
                OpeningJob.ticket_id == Ticket.id,
                OpeningJob.scope == settings.gate_scope,
                OpeningJob.state == "TICKET_REVIEWABLE",
            )
            .exists()
            | select(FundingDelivery.sid)
            .where(
                FundingDelivery.ticket_id == Ticket.id,
                FundingDelivery.scope == settings.gate_scope,
                FundingDelivery.state == "READY",
            )
            .exists(),
            Ticket.scope == settings.gate_scope,
            Ticket.status == "OPEN",
            Ticket.channel.is_(None),
            Ticket.expires_at <= now,
        )
        .order_by(Ticket.expires_at)
        .limit(1)
        .with_for_update(of=Ticket, skip_locked=True)
    )
    if not t or await db.get(TicketClaim, t.id):
        return False
    t.status = "EXPIRED"
    for r in (
        await db.scalars(
            select(Reservation)
            .where(
                Reservation.scope == t.scope,
                Reservation.ticket_id == t.id,
                Reservation.status == "ACTIVE",
            )
            .with_for_update()
        )
    ).all():
        r.status = "RELEASED"
    await append_audit_event(
        db, scope=t.scope, actor="system", event_type="UNCLAIMED_REVIEW_EXPIRED", causal_refs=[t.id]
    )
    return True


async def fund_job(db, j, now):
    """Caller holds the job row lock. Review mode consumes capacity only."""
    run = await db.get(ActivationRun, j.run_id, with_for_update=True)
    batch = await db.get(DeskScan, run.scan_id)
    a = await db.get(StrategyActivation, run.activation_id)
    result = run.result.copy()
    decisions = [dict(d) for d in result["orderDecisions"]]
    target = next(d for d in decisions if (d["signalId"], d["eventKey"]) == (j.signal, j.event))
    p = await db.get(OpeningPreflight, j.id)
    try:
        if (
            not a
            or a.scope != j.scope
            or a.actor != settings.OWNER_SUBJECT
            or not a.active
            or a.revision != run.revision
            or a.version not in {VERSION, BASIC_VERSION}
            or a.version != run.version
        ):
            ts.deny("ACTIVATION_CHANGED")
        if not p:
            ts.deny("OPENING_PREFLIGHT_UNAVAILABLE")
        if not j.due <= now < j.deadline:
            ts.deny("OPENING_WINDOW_MISSED")
        if (a.requested_limits or {}).get("timedExitPolicy") != "CURRENT_GRANT_SESSION20_V1":
            ts.deny("CURRENT_GRANT_TIMED_EXIT_REQUIRED")
        t = p.terms
        if (
            t["accountId"] != a.account_id
            or t["grantDigest"] != (a.signed_grant or {}).get("digest")
            or t["eventKey"] != j.event
            or t["revision"] != a.revision
            or t["scope"] != j.scope
        ):
            ts.deny("OPENING_PREFLIGHT_BINDING_MISMATCH")
        op, cl = entry_window(batch.session)
        if run.version == BASIC_VERSION:
            from app.models.opening import BasicObservation
            from app.research.sec_basic_entry import window

            observation = await db.get(BasicObservation, j.id)
            actual = observation.outcome if observation else None
            if (
                not actual
                or actual.get("state") != "PRICE_CHECK_PASSED"
                or any(
                    actual.get(k) != t.get(k)
                    for k in ("assetId", "quoteRef", "openingPrice", "quoteAt", "bid", "ask")
                )
                or window((op, cl)) != (j.due, j.deadline)
            ):
                ts.deny("BASIC_OBSERVATION_MISMATCH")
        observed = datetime.fromisoformat(t["observedAt"])
        quote_at = datetime.fromisoformat(t["quoteAt"])
        if not op <= quote_at <= now or (now - quote_at).total_seconds() > 10:
            ts.deny("STALE_OPENING_QUOTE")
        user = User(a.actor, None, a.scope)
        # Roll back partially staged rows if claim validation vetoes the ticket.
        async with db.begin_nested():
            review = (a.requested_limits or {}).get("entryApproval") == "OWNER_REVIEW"
            ticket = await (issue if review else reserve_and_authorize)(
                db,
                user,
                signal_id=p.signal_id,
                account_id=a.account_id,
                risk_id=p.risk_id,
                policy_id=t["policyId"],
                sector=t["sector"],
                fee=Decimal(t["feeUsd"]),
                observed_at=observed,
                expires_at=min(datetime.fromisoformat(t["expiresAt"]), j.deadline),
                quote=Quote(
                    t["assetId"],
                    quote_at,
                    op,
                    cl,
                    Decimal(t["openingPrice"]),
                    Decimal(t["bid"]),
                    Decimal(t["ask"]),
                    t["quoteRef"],
                ),
                grant_ref=GrantReference(a.id, a.revision, j.event, run.id, j.signal),
            )
        j.state = "TICKET_REVIEWABLE" if review else "TICKET_AUTHORIZED"
        j.ticket_id = ticket.id
        target.update(state=j.state, ticketId=ticket.id, reasonCodes=[])
    except HTTPException as exc:
        j.state = "BLOCKED"
        j.reason = exc.detail["error"]
        target.update(state=j.state, reasonCodes=[j.reason])
    except (KeyError, TypeError, ValueError, ArithmeticError):
        j.state = "BLOCKED"
        j.reason = "OPENING_EVIDENCE_INVALID"
        target.update(state=j.state, reasonCodes=[j.reason])
    run.result = result | dict(orderDecisions=decisions)
    return True
