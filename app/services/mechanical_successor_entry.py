"""Single-use successor handoff. No send after a failed/uncertain claim commit."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.brokers import momentum_updates as ws
from app.brokers.alpaca_paper import stamp
from app.brokers.mechanical_reader import ReceiptReader
from app.config import settings
from app.database import engine
from app.research import entry_timing
from app.research.decisions import digest
from app.services import mechanical_gateway as g
from app.services.mechanical_fence import fence
from app.services.mechanical_replay import check_capacity
from app.services.standing_grant import pinned
from app.services.standing_probe import order_at
from app.services.standing_worker_identity import verify
from app.services.validation_book import first_entry_book


async def sample(db, ctx, proposal, baseline, now):
    # Rebuild the order with current underwriting, rather than accepting a
    # stale approval-time quote or extending the underwriting's expiration.
    fresh = await order_at(
        now, False, native=ctx["native"], policy={"entryTiming": entry_timing.OPEN}
    )
    terms = proposal["order"]
    if any(
        fresh[k] != terms.get(k)
        for k in (
            "kind",
            "asset",
            "symbol",
            "qty",
            "side",
            "limit",
            "stop",
            "target",
            "feeBound",
            "orderClass",
            "tif",
            "extendedHours",
            "validFrom",
            "cancelAt",
            "exitPolicy",
            "standingPricing",
            "tick",
            "timeExit",
            "entryTiming",
        )
    ):
        raise ValueError("SUCCESSOR_ORDER_CHANGED")
    book = await first_entry_book(
        db, ctx["desk"], ctx["native"], ctx["original"], fresh, baseline, stream=ws.updates
    )
    # This read runs as the gateway principal, not as the receipt collector.
    # A lost lease or a competing executor cannot use a previously witnessed GO.
    from app.services import dated_trial

    if await g.checks.stream_witness(db, ctx["native"]) != (
        dated_trial.BOOT,
        ws.updates.generation,
    ):
        raise ValueError("SUCCESSOR_WORKER_LEASE_CHANGED")
    return fresh, book


async def tick(original, successor):
    from app.database import async_session_factory
    from app.validation_worker import EntryTrace, enabled, request

    enabled()

    class Trace(EntryTrace):
        async def record(self, stage, outcome, *, client=None):
            async with async_session_factory.begin() as db:
                saved = await db.scalar(
                    text("""insert into mechanical_observations_v2(native,observed_at,receipt,blocked)
                    select o.native,o.observed_at,o.receipt||jsonb_build_object('entryTransport',cast(:r as jsonb)),o.blocked
                    from mechanical_observations_v2 o join mechanical_pairs_v2 v using(native)
                    join mechanical_claims_v2 c on c.successor=v.successor and c.kind='ENTRY'
                    where v.successor=:s and c.client=v.successor_client and v.native=:n
                    order by o.seq desc limit 1 returning seq"""),
                    dict(
                        s=successor,
                        n=settings.MOMENTUM_VALIDATION_ACCOUNT_ID,
                        r=json.dumps(
                            dict(
                                stage=stage,
                                outcome=outcome,
                                status=self.status,
                                attempt=self.ref,
                                client="pv2-" + successor[:40],
                            )
                        ),
                    ),
                )
                if saved is None:
                    raise ValueError("SUCCESSOR_TRACE_UNAVAILABLE")

    async def traced(method, path, *, deadline, json):
        gen = ws.updates.generation
        async with async_session_factory() as db:
            ctx = await g.checks.context(db, original, "PREFLIGHT")
        trace = Trace(successor, asset=ctx["asset"])

        def valid():
            if (
                datetime.now(UTC) >= deadline
                or not ws.updates.connected
                or ws.updates.native != ctx["native"]
                or ws.updates.generation != gen
            ):
                raise ValueError("SUCCESSOR_FINAL_HANDOFF_EXPIRED")

        trace.recheck = valid
        async with trace.observe():
            await request(
                method, path, json=json, deadline=deadline, entry_trace=trace, recheck=valid
            )

    return await _tick(
        original,
        successor,
        engine,
        ReceiptReader,
        sample,
        traced,
        lambda: datetime.now(UTC),
        verify,
        pinned,
        ws.updates,
    )


async def _tick(
    original, successor, db_engine, reader, sampler, send, clock, verify_role, check_gate, stream
):
    async with db_engine.connect() as cx:
        sessions = async_sessionmaker(cx, expire_on_commit=False)
        try:
            async with sessions.begin() as db:
                await verify_role(db)
                ctx = await g.checks.context(db, original, "PREFLIGHT")
                if (
                    ctx["successor"] != successor
                    or ctx["native"] != settings.MOMENTUM_VALIDATION_ACCOUNT_ID
                    or not stamp(ctx["nextOpening"])
                    <= clock()
                    < stamp(ctx["nextOpening"]) + timedelta(minutes=1)
                ):
                    return
            await fence(cx, ctx["scope"], ctx["native"], ctx["asset"], session=True)
            async with sessions.begin() as db:
                if await db.scalar(
                    text("select 1 from mechanical_claims_v2 where successor=:s and kind='ENTRY'"),
                    {"s": successor},
                ):
                    return
                row = (
                    (
                        await db.execute(
                            text("""select v.proposal,s.baseline from mechanical_pairs_v2 v
                    join standing_sleeves s using(native) where v.successor=:s"""),
                            {"s": successor},
                        )
                    )
                    .mappings()
                    .one()
                )
            data = {}
            pair = await g._recover(original, successor, sessions, reader, clock, inspect=data)
            if (
                pair["latched"]
                or not pair["receipt"].get("cashReconciled")
                or not data
                or data["rows"]
                or data["parents"] != {original: None, successor: None}
            ):
                return
            reserve = pair["receipt"]["lots"][original]
            gen = stream.generation

            async def final(db):
                await check_gate(db, ctx["scope"], ctx["desk"], ctx["native"])
                if (
                    digest(row["proposal"]) != successor
                    or not stream.connected
                    or stream.native != ctx["native"]
                    or stream.generation != gen
                ):
                    raise ValueError("SUCCESSOR_BINDING_CHANGED")
                approval = await g.handoff_check(db, original, successor, clock())
                # Only the one historical, ticket-derived UNKNOWN incident
                # acknowledged in this particular consent can be excepted.
                if await db.scalar(
                    text("""select exists(select 1 from alerts where scope=:s and severity='CRITICAL'
                    and acknowledged_at is null and alert_type<>'EXTERNAL_UNPROTECTED'
                    and not(id=:id and alert_type='EXIT_PENDING'))"""),
                    dict(s=ctx["scope"], id=digest([original, "TIMED_EXIT_PENDING"])),
                ):
                    raise ValueError("UNRELATED_CRITICAL_INCIDENT")
                fresh, book = await sampler(db, ctx, row["proposal"], row["baseline"], clock())
                check_capacity(reserve, fresh, book, ctx["native"], clock())
                return approval, fresh, book

            client = ctx["successorClient"]
            async with sessions.begin() as db:
                approval, _, _ = await final(db)
                command = dict(
                    kind="ENTRY",
                    ticket=successor,
                    client=client,
                    grant=approval["grant"],
                    preflight=approval["preflight"],
                )
                won = await db.scalar(
                    text("""insert into mechanical_claims_v2(successor,kind,client,command,preflight)  # noqa: E501
                    values(:s,'ENTRY',:c,cast(:cmd as jsonb),:p) on conflict do nothing returning successor"""),  # noqa: E501
                    dict(s=successor, c=client, cmd=json.dumps(command), p=approval["preflight"]),
                )
            if not won:
                return
            # This stack frame alone owns the successful commit. Restart,
            # timeout, post-claim failure or lost ACK never reaches another send.
            async with sessions.begin() as db:
                again, order, book = await final(db)
                if again != approval:
                    raise ValueError("SUCCESSOR_APPROVAL_CHANGED")
            r = reader()
            try:
                if (
                    await r.parent(ctx["originalClient"]) is not None
                    or await r.parent(client) is not None
                ):
                    # Persist positive evidence and latch before returning.
                    await g._recover(original, successor, sessions, reader, clock)
                    return
            finally:
                await r.close()
            cutoff = min(
                stamp(ctx["nextOpening"]) + timedelta(minutes=1),
                book["at"] + timedelta(seconds=5),
                book["quoteAt"] + timedelta(seconds=10),
                stamp(order["underwriting"]["validUntil"]),
            )
            check_capacity(reserve, order, book, ctx["native"], clock())
            if (
                clock() >= cutoff
                or not stream.connected
                or stream.native != ctx["native"]
                or stream.generation != gen
            ):
                return
            async with asyncio.timeout(3):
                await send(
                    "POST",
                    "",
                    deadline=cutoff,
                    json=dict(
                        symbol="AAPL",
                        qty="1",
                        client_order_id=client,
                        side="buy",
                        type="limit",
                        limit_price=order["limit"],
                        order_class="bracket",
                        time_in_force="gtc",
                        extended_hours=False,
                        take_profit=dict(limit_price=order["target"]),
                        stop_loss=dict(stop_price=order["stop"]),
                    ),
                )
        finally:
            await cx.invalidate()
