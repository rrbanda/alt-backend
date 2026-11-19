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
from app.models.risk import Reservation, RiskSnapshot
from app.models.strategy import ScanRun, Signal, Strategy
from app.models.ticket import Ticket, TicketLeg
from app.services import ticket_service as ts
from app.services.audit import append_audit_event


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
):
    """Trusted issuer inputs, never browser-supplied underwriting facts.

    The only enabled profile is offline. Paper profile needs independent qualification.
    Sector, freshness interval and fee bound are supplied by the internal preflight.
    """
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"test", "paper"}:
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
        or not risk.funding_evidence_ref
        or risk.settled_cash_usd is None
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
                Strategy.status.in_(
                    ["PAPER_ELIGIBLE"]
                    if settings.ENVIRONMENT == "paper"
                    else ["PAPER_ELIGIBLE", "RESEARCH_ONLY"]
                ),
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
    if (
        not quote.source_ref
        or quote.instrument_id != signal.instrument_id
        or not quote.session_open <= quote.observed_at <= now < expires_at <= quote.session_close
        or quote.observed_at < observed_at
        or (expires_at - observed_at).total_seconds() > 60
        or not all(p.is_finite() for p in (quote.bid, quote.ask, quote.opening_price))
        or not signal.stop_price < quote.opening_price <= signal.proposed_bound
        or not signal.stop_price < quote.bid <= quote.ask <= signal.proposed_bound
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
        units = int(
            min(
                (cash - fee) / bound,
                concentration / bound,
                (min(risk.equity_usd * risk.risk_fraction, heat) - fee) / (bound - stop),
            )
        )
        if units < 1:
            ts.deny("CAPACITY_EXHAUSTED")
        ticket = Ticket(
            id=str(uuid4()),
            scope=user.scope,
            signal_id=signal.id,
            strategy_version=strategy.version,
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
            mode="PAPER" if settings.ENVIRONMENT == "paper" else "TEST",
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
    ticket.manifest_digest = sha256(ts.canonical_manifest(ticket, [leg])).hexdigest()
    await db.flush()
    await ts.checked_manifest(db, ticket, [leg])
    await append_audit_event(
        db,
        scope=user.scope,
        actor=user.id,
        event_type="CAPACITY_RESERVED_FOR_TICKET",
        causal_refs=[ticket.id, leg.id, risk.id, quote.source_ref, risk.funding_evidence_ref],
    )
    return ticket
