"""Paper-validation interlock only. No broker transport or legacy gate write."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import text

from app.brokers import alpaca_paper as paper
from app.config import settings as s
from app.research.decisions import digest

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


async def _lock(db, desk, native, *, read_only=False, ident=None):
    if not s.MOMENTUM_STANDING_PAPER or s.MOMENTUM_PAPER_AUTO or not ident:
        raise ValueError("STANDING_INTENT_REQUIRED")
    from app.services.standing_probe import check

    return await check(db, desk, native, ident, lock=not read_only)


def owner(user):
    if not s.OWNER_SUBJECT or user.id != s.OWNER_SUBJECT or user.scope != s.gate_scope:
        raise ValueError("VALIDATION_OWNER_REQUIRED")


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


async def dispatch_once(factory, engine, desk, native, ident, *, sample, send, clock, trace=None):
    """The sole validation handoff. `send` is one bounded inline request, no queued
    writes, background tasks or retries. An ambiguous claim commit never reaches send.
    The connection-scoped fence spans final validation and I/O, not a DB transaction.
    """
    book = await sample()
    async with factory.begin() as db:
        cid = await claim(db, desk, native, ident, clock(), book)
        asset = await db.scalar(
            text("select terms->'order'->>'asset' from paper_validation_tickets where id=:i"),
            {"i": ident},
        )
    # Never take this branch on restart: claim is already consumed.
    if trace is not None:
        trace.stage = "FINAL_BOOK"
    try:
        book = await sample()
    except Exception as exc:
        logging.warning("Paper entry: final book failed before transport (%s)", type(exc).__name__)
        raise
    entered_send = False
    if trace is not None:
        trace.stage = "FINAL_FENCE"
    async with engine.connect() as cx:
        try:
            from app.services.mechanical_fence import fence

            await fence(cx, s.gate_scope, native, asset, session=True)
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

            def check_freshness():
                now = clock()
                if min(row["expires"], row["gate_expires"]) <= now:
                    raise ValueError("VALIDATION_HANDOFF_INVALIDATED")
                preflight(row["terms"]["order"], book, native, now)

            check_freshness()
            if trace is not None:
                trace.recheck = check_freshness
            async with asyncio.timeout(3):
                entered_send = True
                return await send(cid, row["terms"])
        except Exception as exc:
            logging.warning(
                "Paper entry: %s (%s)",
                "send callback failed; reconcile exact ID"
                if entered_send
                else "final validation failed before transport",
                type(exc).__name__,
            )
            raise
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
