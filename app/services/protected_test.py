"""AR-002/003: independent, operator-signed protected paper ticket (one per native account).

Shared CLI/HTTP service. Requires an enrolled risk-funded isolated account.
A preview does not create an intent, reservation or broker order.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from decimal import localcontext
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select

from app.config import settings
from app.models.account import Account
from app.models.book_snapshot import BookSnapshot
from app.models.mandate import Mandate
from app.models.order import OrderProjection, OrderWalEvent
from app.models.risk import Reservation, RiskSnapshot
from app.models.ticket import Ticket, TicketClaim, TicketLeg
from app.services import ticket_service as ts
from app.services import shared_paper_book as shared
from app.services import paper_balance
from app.services.audit import append_audit_event
from app.services.strategy_execution_policy import ProtectedEntry, size_limits

POLICY = "OPERATOR_PROTECTED_PAPER_V1"
SHARED = "OPERATOR_PROTECTED_SHARED_PAPER_V1"


def direct(t):
    return (
        t.policy_version in {POLICY, SHARED, paper_balance.POLICY}
        and t.signal_id is None
        and t.strategy_version is None
    )


def guard():
    if (
        settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT not in {"paper", "test"}
        or settings.BOT_MODE != "PAPER"
        or settings.PAPER_AUTO_APPROVE
        or not settings.POSTFILL_PAPER_ENABLED
        or not settings.INSTALLATION_ID.startswith("paper-conformance-")
        or not settings.OWNER_SUBJECT
        or not settings.PROTECTED_TEST_MAX_USD
    ):
        raise ValueError("Dedicated protected paper conformance installation required")


def command_key(leg):
    return "protected-test:" + sha256(leg.broker_account_ref.encode()).hexdigest()


async def prepare(db, user, account_id, asset, symbol, limit, stop, fee):
    """Internal preview. Require a full, empty funded book, never synthesize risk or cash."""
    import json
    import re

    from app.brokers import postfill

    guard()
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", symbol):
        ts.deny("INVALID_SYMBOL")
    for price in (limit, stop):
        if (
            not price.is_finite()
            or not 0 < price <= settings.PROTECTED_TEST_MAX_USD
            or price != price.quantize(D(".01") if price >= 1 else D(".0001"))
        ):
            ts.deny("INVALID_PRICE_INCREMENT")
    if user.id != settings.OWNER_SUBJECT or user.scope != settings.gate_scope:
        ts.deny("INVALID_SCOPE")
    if await ts.locked_gate(db, user.scope) != "OPEN":
        ts.deny("TRADING_GATE_CLOSED")
    acct = await db.get(Account, account_id, with_for_update=True)
    if (
        not acct
        or acct.scope != user.scope
        or not acct.broker_account_ref
        or acct.provider != "ALPACA"
        or acct.method != "BROKER_READ"
        or acct.type != "TAXABLE"
        or acct.disconnected_at
        or acct.sync_status != "SYNCED"
    ):
        ts.deny("ACTIVE_ALPACA_BINDING_REQUIRED")
    now = datetime.now(UTC)
    risk = await db.scalar(
        select(RiskSnapshot)
        .where(RiskSnapshot.scope == user.scope, RiskSnapshot.funded_account_id == account_id)
        .order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc())
        .limit(1)
    )
    book = await db.scalar(
        select(BookSnapshot)
        .where(
            BookSnapshot.scope == user.scope,
            BookSnapshot.account_id == account_id,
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
        not risk
        or not risk.funding_evidence_ref
        or (risk.settled_cash_usd is None and not settings.PROTECTED_TEST_ALPACA_BALANCES)
        or risk.remaining_heat_usd is None
        or risk.gross_exposure_usd is None
        or not 0 <= risk.gross_exposure_usd <= risk.equity_usd
        or risk.equity_usd != risk.household_equity_usd
        or not 0 < risk.risk_fraction <= D(".0075")
        or not book
        or not book.matched
        or book.snapshot_type != "FULL"
        or book.control_total != risk.equity_usd
        or not mandate
        or (mandate.desk_terms or {}).get("accountIds") != [account_id]
    ):
        ts.deny("VERIFIED_FUNDED_BOOK_REQUIRED")
    asof = min(book.as_of_utc, risk.as_of_utc)
    expires = asof + timedelta(seconds=60)
    if max(book.as_of_utc, risk.as_of_utc) > now or expires <= now:
        ts.deny("FUNDING_EVIDENCE_EXPIRED")
    inventory = None
    balance_terms = None
    cash = risk.settled_cash_usd
    if settings.PROTECTED_TEST_ALPACA_BALANCES:
        balance_terms, cash = await paper_balance.snapshot(acct, mandate, risk)
    try:
        with localcontext() as ctx:
            ctx.prec = 90
            cap, held, pending = [
                {k: D(v) for k, v in json.loads(raw).items()}
                for raw in (risk.sector_caps, risk.existing_sector_usd, risk.pending_reserves)
            ]
            if (
                not cap
                or held.keys() != cap.keys()
                or pending.keys() != cap.keys()
                or not all(0 < n <= 1 for n in cap.values())
                or any(not n.is_finite() or n < 0 for n in held.values())
                or any(n != 0 for n in pending.values())
                or sum(held.values()) != risk.gross_exposure_usd
                or cash > risk.equity_usd - risk.gross_exposure_usd
            ):
                ts.deny("UNRECONCILED_FUNDED_BOOK")
            # No caller-provided sector classification: use the tightest actual headroom.
            headroom = min(risk.equity_usd * v - held[k] for k, v in cap.items())
            if risk.gross_exposure_usd:
                inventory = await shared.booked_inventory(db, book, asset)
    except (ValueError, TypeError, AttributeError, ArithmeticError):
        ts.deny("UNRECONCILED_FUNDED_BOOK")
    entry = ProtectedEntry(limit, stop)
    if not fee.is_finite() or fee <= 0 or fee.as_tuple().exponent < -18:
        ts.deny("FEE_BOUND_REQUIRED")
    with localcontext() as ctx:
        ctx.prec = 90
        if (
            limit + fee > settings.PROTECTED_TEST_MAX_USD
            or min(
                size_limits(
                    entry,
                    cash=cash,
                    sector=headroom,
                    risk=risk.equity_usd * risk.risk_fraction,
                    heat=risk.remaining_heat_usd,
                    fees=fee,
                ).values()
            )
            < 1
        ):
            ts.deny("CAPACITY_EXHAUSTED")
    if await db.scalar(
        select(Reservation.id)
        .where(Reservation.scope == user.scope, Reservation.status == "ACTIVE")
        .limit(1)
    ):
        ts.deny("UNRECONCILED_COMMITMENT")
    tid = str(uuid4())
    leg = TicketLeg(
        id=str(uuid4()),
        ticket_id=tid,
        account_id=account_id,
        side="BUY",
        quantity=D(1),
        broker_account_ref=acct.broker_account_ref,
    )
    if await db.scalar(
        select(TicketClaim.ticket_id).where(
            TicketClaim.scope == user.scope, TicketClaim.command_key == command_key(leg)
        )
    ):
        ts.deny("CONFORMANCE_ALREADY_USED")
    t = Ticket(
        id=tid,
        scope=user.scope,
        mode="PAPER" if settings.ENVIRONMENT == "paper" else "TEST",
        instrument_id=str(UUID(asset)),
        display_ticker=symbol,
        policy_version=paper_balance.POLICY if balance_terms else SHARED if inventory else POLICY,
        broker_balance_terms=json.dumps(balance_terms, sort_keys=True) if balance_terms else None,
        inventory_digest=inventory,
        protection_policy=postfill.PROFILE,
        quote_policy="IEX_REGULAR_V1",
        conformance_fee_usd=fee,
        bound_price=limit,
        stop_price=stop,
        proposed_shares=D(1),
        revision=1,
        evidence_at=asof,
        evidence_expires_at=expires,
        expires_at=expires,
        created_at=now,
        entry_tif="DAY",
        stop_tif="GTC",
        idempotency_key=tid,
        source_revision=shared.funding_digest(risk, fee)
        if inventory or balance_terms
        else sha256(f"{ts._decimal(fee)}:{risk.funding_evidence_ref}".encode()).hexdigest(),
        snapshot_revision=book.id,
        risk_snapshot_id=risk.id,
        mandate_revision=mandate.revision,
        status="OPEN",
    )
    t.manifest_digest = sha256(ts.canonical_manifest(t, [leg])).hexdigest()
    return t, leg


async def authorize(db, user, t, leg, fee, key_id, signature):
    """Caller loads the pinned preview, then uses one atomic transaction."""
    guard()
    if (
        not direct(t)
        or leg.ticket_id != t.id
        or (t.scope, user.id) != (settings.gate_scope, settings.OWNER_SUBJECT)
        or user.scope != t.scope
    ):
        ts.deny("INVALID_SCOPE")
    if await ts.locked_gate(db, t.scope) != "OPEN":
        ts.deny("TRADING_GATE_CLOSED")
    frozen = ts.canonical_manifest(t, [leg])
    await ts.verify_signer(db, user.id, t.scope, key_id, signature, frozen)
    # Reconstruct all currently permitted economic terms from trusted funding
    # again; ignore only the newly generated ids/timestamps when comparing.
    fresh, fresh_leg = await prepare(
        db,
        user,
        leg.account_id,
        t.instrument_id,
        t.display_ticker,
        t.bound_price,
        t.stop_price,
        fee,
    )
    fresh.id = t.id
    fresh.created_at = t.created_at
    fresh_leg.id = leg.id
    if (
        ts.canonical_manifest(fresh, [fresh_leg]) != frozen
        or sha256(frozen).hexdigest() != t.manifest_digest
    ):
        ts.deny("CONFORMANCE_PREVIEW_CHANGED")
    now = datetime.now(UTC)
    if not t.evidence_at <= t.created_at <= now < t.expires_at:
        ts.deny("TICKET_OR_EVIDENCE_EXPIRED")
    t.status = "AUTHORIZED"
    t.channel = "GATEWAY"
    t.authorized_at = now
    # Freeze only after the leg exists; migration 0003 prevents changes to
    # either side once the digest is visible.
    fingerprint = t.manifest_digest
    t.manifest_digest = None
    db.add(t)
    await db.flush()
    db.add(leg)
    await db.flush()
    t.manifest_digest = fingerprint
    await db.flush()
    db.add(
        Reservation(
            id=str(uuid4()),
            scope=t.scope,
            ticket_id=t.id,
            leg_id=leg.id,
            account_id=leg.account_id,
            sector="CONFORMANCE",
            reserved_shares=D(1),
            reserved_usd=t.bound_price,
            fee_usd=fee,
            status="ACTIVE",
        )
    )
    db.add(
        TicketClaim(
            ticket_id=t.id,
            scope=t.scope,
            actor=user.id,
            command_key=command_key(leg),
            request_digest=t.manifest_digest,
            channel="GATEWAY",
            manifest=frozen.decode(),
            signature_hex=signature,
            enrolled_key_id=key_id,
            result_json=ts.view(t, [leg]).model_dump_json(),
        )
    )
    db.add(
        OrderWalEvent(
            scope=t.scope, leg_id=leg.id, event_type="INTENT", quantity=D(1), price=t.bound_price
        )
    )
    db.add(OrderProjection(id=str(uuid4()), leg_id=leg.id, status="INTENT", updated_at=now))
    await db.flush()
    from app.services import postfill_engine

    await postfill_engine.stage(db, t, leg, user)
    await append_audit_event(
        db,
        scope=t.scope,
        actor=user.id,
        event_type="PROTECTED_PAPER_TEST_AUTHORIZED",
        causal_refs=[t.id, leg.id, t.risk_snapshot_id, t.manifest_digest],
    )


async def authorize_manifest(db, user, raw, key_id, signature):
    """Rebuild the exact preview from current trusted funding before claiming it."""
    import json

    if len(raw) > 32768:
        raise ValueError("Preview too large")
    m = json.loads(raw)
    (signed_leg,) = m["legs"]
    fee = D(m["maxFeeUsd"])
    ticket, leg = await prepare(
        db,
        user,
        signed_leg["account"],
        m["instrument"],
        m["ticker"],
        D(m["limit"]),
        D(m["stop"]),
        fee,
    )
    ticket.id = leg.ticket_id = str(UUID(m["ticket"]))
    leg.id = str(UUID(signed_leg["id"]))
    ticket.idempotency_key = ticket.id
    ticket.created_at = datetime.fromisoformat(m["issued"])
    ticket.manifest_digest = sha256(raw).hexdigest()
    if ts.canonical_manifest(ticket, [leg]) != raw:
        ts.deny("CONFORMANCE_PREVIEW_CHANGED")
    await authorize(db, user, ticket, leg, fee, key_id, signature)
    return ticket.id
