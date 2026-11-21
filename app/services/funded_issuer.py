"""AR-002/004, BT3. Issue into the qualified internal profile; no broker I/O."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal as D
from decimal import localcontext
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select

from app.config import settings
from app.models.account import Account
from app.models.book_snapshot import BookSnapshot
from app.models.mandate import Mandate
from app.models.risk import GrantCharge, Reservation, RiskSnapshot
from app.models.strategy import ScanRun, Signal, Strategy
from app.models.ticket import Ticket, TicketLeg
from app.services import grant_budget
from app.services import ticket_service as ts
from app.services.audit import append_audit_event
from app.services.strategy_execution_policy import ProtectedEntry, size_limits, within_bounds


@dataclass(frozen=True)
class Quote:
    instrument_id: str
    observed_at: datetime
    session_open: datetime
    session_close: datetime
    opening_price: D
    bid: D
    ask: D
    source_ref: str


async def issue(
    db,
    user,
    *,
    signal_id,
    account_id,
    risk_id,
    sector,
    fee,
    observed_at,
    expires_at,
    policy_id,
    quote: Quote,
    grant_ref: grant_budget.GrantReference | None = None,
    day_inputs=None,
):
    """Trusted issuer inputs, never browser-supplied underwriting facts.

    The only enabled profile is offline. Paper profile needs independent qualification.
    Sector, freshness interval and fee bound are supplied by the internal preflight.
    """
    from app.brokers import postfill

    managed = settings.ENVIRONMENT == "paper"
    if managed:
        postfill.enabled()
    if (
        settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT not in {"paper", "test"}
        or (managed and not grant_ref)
    ):
        ts.deny("EXECUTION_PROFILE_UNQUALIFIED", 403)
    if await ts.locked_gate(db, user.scope) != "OPEN":
        ts.deny("TRADING_GATE_CLOSED")
    # Gate row is the house-wide mutex, including the first reservation on two
    # distinct funded accounts. Acquire account before ticket/leg/reservation rows.
    acct = await db.scalar(
        select(Account)
        .where(Account.id == account_id, Account.scope == user.scope)
        .with_for_update()
    )
    if (
        not acct
        or not acct.broker_account_ref
        or acct.disconnected_at
        or acct.sync_status != "SYNCED"
        or acct.type == "PLAN_401K"
    ):
        ts.deny("FUNDED_ACCOUNT_UNAVAILABLE")
    if managed and (acct.provider != "ALPACA" or acct.method != "BROKER_READ"):
        ts.deny("ALPACA_ACCOUNT_REQUIRED")
    now = datetime.now(UTC)
    if (
        not observed_at <= now < expires_at
        or not policy_id
        or not sector
        or not isinstance(fee, D)
        or not fee.is_finite()
        or fee < 0
        or fee.as_tuple().exponent < -18
    ):
        ts.deny("INVALID_PREFLIGHT")
    key = sha256(f"{signal_id}:{acct.id}".encode()).hexdigest()
    prior = await db.scalar(
        select(Ticket).where(Ticket.scope == user.scope, Ticket.idempotency_key == key)
    )
    if prior:
        ts.deny("SIGNAL_ALREADY_ISSUED")
    risk = await db.scalar(
        select(RiskSnapshot)
        .where(RiskSnapshot.scope == user.scope, RiskSnapshot.funded_account_id == account_id)
        .order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc())
        .limit(1)
        .with_for_update(read=True)
    )
    if (
        not risk
        or risk.id != risk_id
        or risk.funded_account_id != account_id
        or not observed_at <= risk.as_of_utc <= now
        or (not risk.funding_evidence_ref and not day_inputs)
        or (risk.settled_cash_usd is None and not day_inputs)
        or risk.remaining_heat_usd is None
    ):
        ts.deny("VERIFIED_FUNDED_CAPACITY_REQUIRED")
    data = (
        await db.execute(
            select(Signal, ScanRun, Strategy)
            .join(ScanRun, ScanRun.id == Signal.scan_run_id)
            .join(Strategy, Strategy.id == ScanRun.strategy_id)
            .where(
                Signal.id == signal_id,
                ScanRun.scope == user.scope,
                Signal.eligibility_status == "ELIGIBLE",
                Strategy.status == "PAPER_ELIGIBLE",
                ScanRun.status == "COMPLETED",
                ScanRun.stale.is_(False),
                ScanRun.completed_at.between(observed_at, now),
            )
            .with_for_update(read=True)
        )
    ).one_or_none()
    if not data:
        ts.deny("QUALIFIED_SIGNAL_REQUIRED")
    signal, scan, strategy = data
    from app.research.day_breakout import ID as DAY_ID

    # The private DAY preflight and reviewed policy are separate from a DB eligibility flag.
    from app.research.day_breakout import VERSION as RULES

    candidate = None
    broker_funding = None
    if strategy.version.startswith(DAY_ID + ".") and (
        strategy.version != RULES or not day_inputs or not grant_ref
    ):
        ts.deny("DAY_EXECUTION_RELEASE_REQUIRED")
    from app.research.sec_yoy import BASIC_VERSION
    from app.research.sec_yoy import VERSION as SEC_VERSION

    if strategy.version == RULES:
        from app.services import day_review, day_execution

        a, run, candidate, p, qualification = await day_review.inputs(
            db, user, account_id, signal_id
        )
        broker_funding = p.terms.get("paperFunding")
        if (
            day_inputs != (p, candidate, qualification)
            or signal.id != candidate["signalId"]
            or signal.instrument_id != candidate["instrumentId"]
            or signal.display_ticker != candidate["symbol"]
            or signal.stop_price != D(candidate["stopUsd"])
            or signal.proposed_bound != D(candidate["limitUsd"])
            or run.id != grant_ref.scheduled_run
            or grant_ref.desk_signal != signal.id
            or grant_ref.source_event_key != signal.id
            or grant_ref.activation_id != a.id
            or grant_ref.activation_revision != a.revision
            or scan.id != run.id
            or p.risk_id != risk_id
            or policy_id != day_execution.PROFILE
            or expires_at
            > min(datetime.fromisoformat(candidate["entryExpiresAt"]), qualification.expires_at)
        ):
            ts.deny("DAY_SIGNAL_BINDING_MISMATCH")
    elif strategy.version in {SEC_VERSION, BASIC_VERSION}:
        from app.services import sec_handoff, sec_qualification

        qualification = await sec_qualification.require(db, user.scope, strategy.version)
        expires_at = min(expires_at, qualification.expires_at)
        await sec_handoff.validate(db, user, grant_ref, signal, account_id, quote)
    else:
        qualification = None
    if (
        not quote.source_ref
        or quote.instrument_id != signal.instrument_id
        or not quote.session_open <= quote.observed_at <= now < expires_at <= quote.session_close
        or quote.observed_at < observed_at
        or (expires_at - observed_at).total_seconds() > 60
        or not all(p.is_finite() for p in (quote.bid, quote.ask, quote.opening_price))
        or not 0 < signal.stop_price < signal.proposed_bound
        or not within_bounds(
            ProtectedEntry(signal.proposed_bound, signal.stop_price),
            quote.opening_price,
            quote.bid,
            quote.ask,
        )
    ):
        ts.deny("QUOTE_OR_SESSION_INELIGIBLE")
    book = await db.scalar(
        select(BookSnapshot)
        .where(
            BookSnapshot.account_id == account_id,
            BookSnapshot.scope == user.scope,
            BookSnapshot.superseded_by.is_(None),
        )
        .order_by(BookSnapshot.effective_utc.desc(), BookSnapshot.id.desc())
        .limit(1)
    )
    mandate = await db.scalar(
        select(Mandate)
        .where(Mandate.scope == user.scope)
        .order_by(Mandate.revision.desc())
        .limit(1)
    )
    if (
        not book
        or not book.matched
        or book.snapshot_type != "FULL"
        or not observed_at <= book.as_of_utc <= now
        or not mandate
    ):
        ts.deny("CURRENT_BOOK_AND_MANDATE_REQUIRED")
    active = (
        await db.execute(
            select(Reservation, Ticket)
            .join(Ticket, Ticket.id == Reservation.ticket_id)
            .where(Reservation.scope == user.scope, Reservation.status == "ACTIVE")
            .order_by(Reservation.id)
            .with_for_update()
        )
    ).all()
    with localcontext() as ctx:
        ctx.prec = 90
        bound, stop = signal.proposed_bound, signal.stop_price
        if (
            not 0 < stop < bound
            or not 0 < risk.risk_fraction <= D(".0075")
            or not 0 < risk.equity_usd <= risk.household_equity_usd
        ):
            ts.deny("INVALID_RISK_OR_ORDER_TERMS")
        try:
            cap = D(json.loads(risk.sector_caps)[sector])
            held = D(json.loads(risk.existing_sector_usd)[sector])
            external = D(json.loads(risk.pending_reserves)[sector])
        except (TypeError, KeyError, ValueError, ArithmeticError):
            ts.deny("SECTOR_COVERAGE_REQUIRED")
        if (
            not all(x.is_finite() for x in (cap, held, external))
            or not 0 < cap <= 1
            or min(held, external) < 0
        ):
            ts.deny("INVALID_SECTOR_EVIDENCE")
        if broker_funding:
            if (
                broker_funding["bookId"] != book.id
                or broker_funding["mandateRevision"] != mandate.revision
                or D(broker_funding["reserveUsd"]) != D(mandate.desk_terms["cashReserveUsd"])
                or D(broker_funding["feeUsd"]) != fee
            ):
                ts.deny("DAY_NATIVE_BALANCE_BINDING_CHANGED")
            cash = D(broker_funding["capacityUsd"])
        else:
            if risk.settled_cash_usd is None or not risk.funding_evidence_ref:
                ts.deny("VERIFIED_FUNDED_CAPACITY_REQUIRED")
            cash = risk.settled_cash_usd
        concentration = risk.household_equity_usd * cap - held - external
        heat = risk.remaining_heat_usd
        for r, t in active:
            if (
                t.scope != user.scope
                or r.fee_usd is None
                or not 0 < t.stop_price < t.bound_price
                or r.reserved_shares <= 0
                or r.reserved_usd != r.reserved_shares * t.bound_price
            ):
                ts.deny("UNRECONCILED_COMMITMENT")
            if r.account_id == account_id:
                cash -= r.reserved_usd + r.fee_usd
            if r.sector == sector:
                concentration -= r.reserved_usd
            heat -= r.reserved_shares * (t.bound_price - t.stop_price) + r.fee_usd
        units = min(
            size_limits(
                ProtectedEntry(bound, stop),
                cash=cash,
                sector=concentration,
                risk=risk.equity_usd * risk.risk_fraction,
                heat=heat,
                fees=fee,
            ).values()
        )
        if units < 1:
            ts.deny("CAPACITY_EXHAUSTED")
        grant_terms = None
        if broker_funding:
            broker_funding = broker_funding | dict(
                otherReservedUsd=format(D(broker_funding["capacityUsd"]) - cash, "f")
            )
        profile = None
        if grant_ref:
            grant_units, grant_terms = await grant_budget.headroom(
                db,
                user,
                account_id,
                strategy.version,
                grant_ref,
                risk,
                active,
                datetime.now(UTC),
                bound,
                fee,
            )
            units = min(units, grant_units)
            from app.models.strategy import StrategyActivation

            a = await db.get(StrategyActivation, grant_ref.activation_id)
            profile = a.requested_limits.get("protectionPolicy")
        if managed and profile != postfill.PROFILE:
            ts.deny("POSTFILL_GRANT_REQUIRED", 403)
        ticket = Ticket(
            id=str(uuid4()),
            scope=user.scope,
            signal_id=signal.id,
            strategy_version=strategy.version,
            qualification_digest=qualification.report_digest if qualification else None,
            day_candidate=candidate,
            broker_balance_terms=json.dumps(broker_funding, sort_keys=True)
            if broker_funding
            else None,
            instrument_id=signal.instrument_id,
            display_ticker=signal.display_ticker,
            bound_price=bound,
            stop_price=stop,
            proposed_shares=D(units),
            idempotency_key=key,
            snapshot_revision=book.id,
            source_revision=scan.id,
            mandate_revision=mandate.revision,
            risk_snapshot_id=risk.id,
            policy_version=policy_id,
            mode="PAPER" if managed else "TEST",
            protection_policy=profile,
            quote_policy=(
                "IEX_REGULAR_V1" if strategy.version in {BASIC_VERSION, RULES} else "SIP_REGULAR_V1"
            )
            if profile
            else None,
            evidence_at=observed_at,
            evidence_expires_at=expires_at,
            expires_at=expires_at,
            entry_tif="DAY",
            stop_tif="GTC",
        )
        db.add(ticket)
        await db.flush()
        leg = TicketLeg(
            id=str(uuid4()),
            ticket_id=ticket.id,
            account_id=acct.id,
            side="BUY",
            quantity=D(units),
            broker_account_ref=acct.broker_account_ref,
        )
        db.add(leg)
        await db.flush()
        db.add(
            Reservation(
                id=str(uuid4()),
                scope=user.scope,
                ticket_id=ticket.id,
                leg_id=leg.id,
                account_id=acct.id,
                sector=sector,
                reserved_shares=units,
                reserved_usd=bound * units,
                fee_usd=fee,
                status="ACTIVE",
            )
        )
        if grant_terms:
            db.add(GrantCharge(ticket_id=ticket.id, charged_usd=bound * units + fee, **grant_terms))
    ticket.manifest_digest = sha256(ts.canonical_manifest(ticket, [leg])).hexdigest()
    await db.flush()
    await ts.checked_manifest(db, ticket, [leg])
    if profile:
        from app.models.protection import EntryRelease

        db.add(
            EntryRelease(
                ticket_id=ticket.id,
                manifest_digest=ticket.manifest_digest,
                signal_id=signal.id,
                scan_id=scan.id,
                strategy_id=strategy.id,
                qualification_trial_id=qualification.trial_id if qualification else None,
                revoked=False,
            )
        )
        await db.flush()
    await append_audit_event(
        db,
        scope=user.scope,
        actor=user.id,
        event_type="CAPACITY_RESERVED_FOR_TICKET",
        causal_refs=[
            ticket.id,
            leg.id,
            risk.id,
            quote.source_ref,
            p.terms["fundingRef"] if broker_funding else risk.funding_evidence_ref,
        ],
    )
    return ticket


async def reserve_and_authorize(db, user, *, grant_ref: grant_budget.GrantReference, **preflight):
    """Internal scheduled handoff. Never callable with browser-supplied preflight inputs."""
    from app.schemas.tickets import RevisionIn

    ticket = await issue(db, user, grant_ref=grant_ref, **preflight)
    result = await ts.claim(
        db,
        ticket.id,
        user.scope,
        user.id,
        f"scheduled:{ticket.id}",
        RevisionIn.model_validate({"expectedRevision": ticket.revision}),
        bounded_grant=True,
    )
    if ticket.protection_policy:
        from app.services.postfill_engine import stage

        legs = await ts.get_ticket_legs(db, ticket.id, user.scope)
        await stage(db, ticket, legs[0], user)
    return result
