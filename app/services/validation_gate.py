"""Paper-validation interlock only. No broker transport or legacy gate write."""

import asyncio
import json
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select, text

from app.brokers import alpaca_paper as paper
from app.config import settings as s
from app.models.account import Account
from app.models.gate import TradingGate
from app.research.decisions import digest
from app.services.audit import append_audit_event

PROFILE = "ALT_MOM_PAPER_VALIDATION_V1"
LIMITS = dict(
    allocation="25000",
    riskPerTrade="125",
    aggregateRisk="500",
    positionNotional="5000",
    slots=5,
    sectorFraction="0.35",
    dailyPauseFraction="0.02",
    drawdownLatchFraction="0.08",
)
ACK = "EXCLUDE_PREEXISTING_HOLDINGS_FROM_VALIDATION_HEAT_ONLY"


@dataclass(frozen=True)
class LegacyHold:
    gate_id: int
    generation: int
    evidence_sha256: str
    basis: str = "VERIFIED_LEGACY_HOLD"


# Deployment-side provenance, never inferred from FROZEN, actor name, or an HTTP body.
# Requires a reviewed immutable source identifying this precise freeze as legacy policy.
LEGACY_HOLDS: dict[tuple[str, str, str], LegacyHold] = {}


async def _lock(db, desk, native, *, read_only=False, ident=None):
    if s.MOMENTUM_STANDING_PAPER:
        from app.services.standing_probe import check

        if not ident:
            raise ValueError("STANDING_INTENT_REQUIRED")
        return await check(db, desk, native, ident, lock=not read_only)
    if s.MOMENTUM_PAPER_AUTO:
        from app.services.paper_auto import check

        if not ident:
            raise ValueError("PAPER_AUTO_REQUIRES_FIXED_INTENT")
        await check(db, desk, native, ident, lock=not read_only)
        return LegacyHold(1, 0, ident, "PAPER_AUTO_ORIGINAL_GENERATION")
    if (
        s.TRADING_MODE != "PAPER"
        or s.ENVIRONMENT not in {"paper", "test"}
        or s.ALPACA_BASE_URL.rstrip("/") not in {paper.PAPER, paper.PAPER + "/v2"}
        or not native
        or s.MOMENTUM_VALIDATION_ACCOUNT_ID != native
    ):
        raise ValueError("VALIDATION_DEPLOYMENT_MISMATCH")
    stmt = select(TradingGate).where(
        TradingGate.environment == s.ENVIRONMENT,
        TradingGate.installation_id == s.INSTALLATION_ID,
    )
    gate = await db.scalar(stmt if read_only else stmt.with_for_update())
    acct = await db.get(Account, desk, with_for_update=not read_only)
    if not acct or acct.scope != s.gate_scope or acct.broker_account_ref != native:
        raise ValueError("VALIDATION_ACCOUNT_CHANGED")
    paper.assert_binding(acct)
    epoch = await db.scalar(
        text("select generation from paper_validation_epochs where scope=:scope"),
        dict(scope=s.gate_scope),
    )
    pin = LEGACY_HOLDS.get((s.gate_scope, desk, native))
    if not pin and gate:
        from datetime import UTC, datetime

        from app.services.validation_recovery import verify

        packet = await db.scalar(
            text("""select packet from paper_validation_recovery_decisions
            where scope=:s and desk=:d and native=:n and generation=:e"""),
            dict(s=s.gate_scope, d=desk, n=native, e=epoch or 0),
        )
        if packet:
            ref = verify(packet, gate, epoch or 0, s.gate_scope, desk, native, datetime.now(UTC))
            pin = LegacyHold(gate.id, epoch or 0, ref, "INDEPENDENT_PROSPECTIVE_RECOVERY")
    if (
        not gate
        or gate.gate_status != "FROZEN"
        or not pin
        or pin.gate_id != gate.id
        or pin.generation != (epoch or 0)
        or len(pin.evidence_sha256) != 64
        or any(c not in "0123456789abcdef" for c in pin.evidence_sha256)
        or pin.basis not in {"VERIFIED_LEGACY_HOLD", "INDEPENDENT_PROSPECTIVE_RECOVERY"}
    ):
        raise ValueError("UNKNOWN_OR_SUPERSEDING_FREEZE")
    return pin


def owner(user):
    if not s.OWNER_SUBJECT or user.id != s.OWNER_SUBJECT or user.scope != s.gate_scope:
        raise ValueError("VALIDATION_OWNER_REQUIRED")


def terms(desk, native, expires, pin):
    return dict(
        profile=PROFILE,
        mode="PAPER",
        strategy="ALT-MOM-01.1.0.0",
        scope=s.gate_scope,
        desk=desk,
        account=native,
        expires=expires.isoformat(),
        limits=LIMITS,
        exception=ACK,
        freezeEvidence=pin.evidence_sha256,
        decisionBasis=pin.basis,
        generation=pin.generation,
    )


async def activate(db, user, desk, native, expires, approved_digest, observation, now):
    """Caller authenticates user and obtains a trusted reconciled baseline outside DB locks."""
    owner(user)
    pin = await _lock(db, desk, native)
    body = terms(desk, native, expires, pin)
    if digest(body) != approved_digest or not now < expires <= now + timedelta(days=1):
        raise ValueError("VALIDATION_APPROVAL_MISMATCH")
    if (
        observation["native"] != native
        or not now - timedelta(seconds=10) <= observation["at"] <= now
        or observation["reconciled"] is not True
        or Decimal(observation["availableCash"]) < 25000
        or Decimal(observation["accountEquity"]) <= 0
        or observation["openOrderIds"]
    ):
        raise ValueError("VALIDATION_BASELINE_UNKNOWN")
    key = dict(
        scope=s.gate_scope,
        desk=desk,
        native=native,
        epoch=pin.generation,
        expires=expires,
        ref=approved_digest,
    )
    baseline = dict(
        accountEquity=observation["accountEquity"],
        availableCash=observation["availableCash"],
        externalAssets=observation["externalAssets"],
        at=observation["at"].isoformat(),
        allocation="25000",
    )
    await db.execute(
        text("""insert into paper_validation_gates
        (scope,desk,native,generation,expires,activation,baseline,state)
        values(:scope,:desk,:native,:epoch,:expires,:ref,
               cast(:baseline as jsonb),'PAPER_TEST_READY')"""),
        key | dict(baseline=json.dumps(baseline)),
    )
    await append_audit_event(
        db,
        scope=user.scope,
        actor=user.id,
        event_type="PAPER_VALIDATION_ACTIVATED",
        causal_refs=[approved_digest, pin.evidence_sha256],
    )


async def entry_gate(db, desk, native, now, *, ident=None):
    pin = await _lock(db, desk, native, ident=ident)
    row = (
        (
            await db.execute(
                text("""select * from paper_validation_gates where scope=:s and desk=:d
        for update"""),
                dict(s=s.gate_scope, d=desk),
            )
        )
        .mappings()
        .one_or_none()
    )
    if (
        not row
        or row["native"] != native
        or row["generation"] != pin.generation
        or row["expires"] <= now
        or row["state"] != "PAPER_TEST_READY"
    ):
        raise ValueError("VALIDATION_ENTRY_DISABLED")
    return row


async def approve_ticket(db, user, desk, native, order, approved_digest, expires, now):
    owner(user)
    from app.services.validation_exit_recovery import POLICY, exact

    if order.get("exitPolicy") == POLICY:
        exact(order)
    g = await entry_gate(db, desk, native, now)
    if (
        not now < expires <= g["expires"]
        or order["asset"] in g["baseline"]["externalAssets"]
        or order["symbol"] == "AMZN"
        or order["kind"] not in {"MECHANICAL", "STRATEGY"}
        or order["side"] != "buy"
        or order["orderClass"] != "bracket"
        or order["extendedHours"] is not False
        or order["tif"] != "gtc"
        or type(order["qty"]) is not int
        or order["qty"] <= 0
    ):
        raise ValueError("INVALID_BOUNDED_TICKET")
    limit, stop, target, fee = (Decimal(order[k]) for k in ("limit", "stop", "target", "feeBound"))
    n = order["qty"]
    if not (
        0 < stop < limit < target
        and fee >= 0
        and limit * n <= 5000
        and (limit - stop) * n + fee <= 125
    ):
        raise ValueError("TICKET_EXCEEDS_SLEEVE_LIMIT")
    body = dict(
        activation=g["activation"],
        generation=g["generation"],
        profile=PROFILE,
        desk=desk,
        native=native,
        order=order,
        scope=user.scope,
        expires=expires.isoformat(),
    )
    if digest(body) != approved_digest:
        raise ValueError("TICKET_DIGEST_MISMATCH")
    await db.execute(
        text("""insert into paper_validation_tickets
       (id,scope,desk,activation,generation,terms,expires)
       values(:id,:scope,:desk,:activation,:generation,cast(:terms as jsonb),:expires)"""),
        dict(
            id=approved_digest,
            scope=user.scope,
            desk=desk,
            activation=g["activation"],
            generation=g["generation"],
            terms=json.dumps(body),
            expires=expires,
        ),
    )
    await append_audit_event(
        db,
        scope=user.scope,
        actor=user.id,
        event_type="PAPER_VALIDATION_TICKET_APPROVED",
        causal_refs=[approved_digest],
    )


def preflight(order, book, native, now):
    """Worker-owned observations, never ticket/API inputs."""
    if order.get("standingPricing") == "ATR14_2R":
        meta = order.get("underwriting") or {}
        if not meta.get("validUntil") or paper.stamp(meta["validUntil"]) <= now:
            raise ValueError("INSTRUMENT_TERMS_EXPIRED")
    if (
        book["native"] != native
        or not book["isOpen"]
        or not book["reconciled"]
        or not book["protected"]
        or not book["streamHealthy"]
        or book["lossPaused"]
        or not now - timedelta(seconds=5) <= book["at"] <= now
        or not now - timedelta(seconds=10) <= book["quoteAt"] <= now
        or order["asset"] in book["occupiedAssets"]
        or not 0 <= book["slots"] < 5
    ):
        raise ValueError("VALIDATION_BOOK_NOT_CURRENT")
    bid, ask = (Decimal(book[k]) for k in ("bid", "ask"))
    px, stop, fee = (Decimal(order[k]) for k in ("limit", "stop", "feeBound"))
    qty = order["qty"]
    notional = qty * px
    risk = qty * (px - stop) + fee
    equity = min(Decimal("25000"), Decimal(book["sleeveEquity"]))
    heat = Decimal(book["openAndReservedRisk"])
    sector = Decimal(book["sectorUsed"])
    if (
        not 0 < stop < bid <= ask <= px
        or 2 * (ask - bid) > (ask + bid) * Decimal(".0015")
        or notional + fee > min(Decimal(book["freeAccountCash"]), Decimal(book["freeSleeveCash"]))
        or min(heat, sector) < 0
        or equity <= 0
        or risk > equity * Decimal(".005")
        or heat + risk > equity * Decimal(".02")
        or notional > equity * Decimal(".20")
        or sector + notional > equity * Decimal(".35")
    ):
        raise ValueError("VALIDATION_RISK_OR_PRICE_CHANGED")


async def claim(db, desk, native, ident, now, book):
    """Reserve one attempt. Only an isolated worker process is eligible."""
    if not s.MOMENTUM_VALIDATION_WORKER or s.BOT_MODE != "PAPER" or s.POSTFILL_PAPER_ENABLED:
        raise ValueError("DEDICATED_VALIDATION_WORKER_REQUIRED")
    g = await entry_gate(db, desk, native, now, ident=ident)
    row = (
        (
            await db.execute(
                text("""select * from paper_validation_tickets where id=:id
        and scope=:scope and desk=:desk for update"""),
                dict(id=ident, scope=s.gate_scope, desk=desk),
            )
        )
        .mappings()
        .one_or_none()
    )
    if (
        not row
        or row["revoked"]
        or row["client_id"]
        or row["expires"] <= now
        or (
            ("authorizationMode" in row["terms"])
            != (s.MOMENTUM_PAPER_AUTO or s.MOMENTUM_STANDING_PAPER)
        )
        or (
            "authorizationMode" in row["terms"]
            and now < paper.stamp(row["terms"]["order"]["validFrom"])
        )
        or row["activation"] != g["activation"]
        or row["generation"] != g["generation"]
        or row["terms"].get("generation") != g["generation"]
        or digest(row["terms"]) != ident
    ):
        raise ValueError("TICKET_NOT_DISPATCHABLE")
    preflight(row["terms"]["order"], book, native, now)
    cid = "pv-" + ident[:40]
    await db.execute(
        text("update paper_validation_tickets set client_id=:cid where id=:id"),
        dict(cid=cid, id=ident),
    )
    await db.execute(
        text("""update paper_validation_gates set state='PAPER_TEST_RUNNING'
                             where scope=:scope and desk=:desk"""),
        dict(scope=s.gate_scope, desk=desk),
    )
    return cid


async def dispatch_once(factory, engine, desk, native, ident, *, sample, send, clock):
    """The sole validation handoff. `send` is one bounded inline request, no queued
    writes, background tasks or retries. An ambiguous claim commit never reaches send.
    The connection-scoped fence spans final validation and I/O, not a DB transaction.
    """
    book = await sample()
    async with factory.begin() as db:
        cid = await claim(db, desk, native, ident, clock(), book)
    # Never take this branch on restart: claim is already consumed.
    book = await sample()
    async with engine.connect() as cx:
        try:
            await cx.execute(
                text("select pg_advisory_lock(hashtextextended('pv-submit:'||:s,0))"),
                dict(s=s.gate_scope),
            )
            await cx.commit()
            from sqlalchemy.ext.asyncio import AsyncSession

            async with AsyncSession(bind=cx) as db:
                pin = await _lock(db, desk, native, read_only=True, ident=ident)
                row = (
                    (
                        await db.execute(
                            text("""select t.*,g.state,g.generation as gate_generation,
                    g.expires as gate_expires from paper_validation_tickets t
                    join paper_validation_gates g using(scope,desk)
                    where t.id=:id and t.client_id=:cid and t.scope=:s and t.desk=:d
                    and g.native=:n and g.activation=t.activation"""),
                            dict(id=ident, cid=cid, s=s.gate_scope, d=desk, n=native),
                        )
                    )
                    .mappings()
                    .one()
                )
                await db.commit()
            now = clock()
            if (
                row["revoked"]
                or row["state"] != "PAPER_TEST_RUNNING"
                or not pin.generation
                == row["generation"]
                == row["gate_generation"]
                == row["terms"]["generation"]
                or digest(row["terms"]) != ident
                or min(row["expires"], row["gate_expires"]) <= now
            ):
                raise ValueError("VALIDATION_HANDOFF_INVALIDATED")
            preflight(row["terms"]["order"], book, native, now)
            async with asyncio.timeout(3):
                return await send(cid, row["terms"])
        finally:
            # Discard physical connection (and its session lock), including on
            # cancellation, rather than returning a locked connection to the pool.
            await cx.invalidate()


async def managing(db, desk, native):
    """Return previously claimed stable lookup IDs even after an emergency stop.
    No dispatch permission; the caller can only read broker state using these IDs."""
    if (
        s.TRADING_MODE != "PAPER"
        or s.ENVIRONMENT not in {"test", "paper"}
        or native != s.MOMENTUM_VALIDATION_ACCOUNT_ID
    ):
        raise ValueError("VALIDATION_ACCOUNT_CHANGED")
    return (
        await db.scalars(
            text("""select t.client_id from paper_validation_tickets t
          join paper_validation_gates g using(scope,desk)
          where g.scope=:scope and g.desk=:desk and g.native=:native
            and t.client_id is not null"""),
            dict(scope=s.gate_scope, desk=desk, native=native),
        )
    ).all()
