"""One-shot Paper procedure worker. Polling can recover but cannot rearm a consumed ticket."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text

from app.brokers import alpaca_paper as p
from app.brokers import momentum_updates as ws
from app.config import settings as s
from app.database import async_session_factory as sessions
from app.database import engine
from app.research.decisions import digest
from app.services.mechanical_history import execution_book
from app.services.momentum_pnl import settlement
from app.services.validation_book import account_sample, first_entry_book
from app.services.validation_gate import dispatch_once
from app.services.validation_order_read import reconcile


def wire(client, terms):
    o = terms["order"]
    from app.services.validation_exit_recovery import POLICY, exact

    if o["exitPolicy"] == POLICY:
        exact(o)
    if (
        o["kind"] != "MECHANICAL"
        or o["qty"] != 1
        or o["symbol"] == "AMZN"
        or o["side"] != "buy"
        or o["orderClass"] != "bracket"
        or o["extendedHours"] is not False
        or o["tif"] != "gtc"
        or o["exitPolicy"] not in {POLICY, "NATIVE_STOP_TARGET_CANCEL_UNFILLED"}
        or not 0 < D(o["stop"]) < D(o["limit"]) < D(o["target"])
        or terms["profile"] != "ALT_MOM_PAPER_VALIDATION_V1"
        or terms["native"] != s.MOMENTUM_VALIDATION_ACCOUNT_ID
        or terms["scope"] != s.gate_scope
        or client != "pv-" + digest(terms)[:40]
    ):
        raise ValueError("EXACT_PROBE_TERMS_REQUIRED")
    return dict(
        symbol=o["symbol"],
        qty="1",
        client_order_id=client,
        side="buy",
        type="limit",
        limit_price=o["limit"],
        order_class="bracket",
        time_in_force="gtc",
        extended_hours=False,
        take_profit=dict(limit_price=o["target"]),
        stop_loss=dict(stop_price=o["stop"]),
    )


def enabled():
    p.configured()
    if (
        not s.MOMENTUM_STANDING_PAPER
        or s.MOMENTUM_PAPER_AUTO
        or s.BOT_MODE != "PAPER"
        or not s.MOMENTUM_VALIDATION_WORKER
        or s.POSTFILL_PAPER_ENABLED
        or not s.MOMENTUM_VALIDATION_ACCOUNT_ID
    ):
        raise ValueError("DEDICATED_VALIDATION_WORKER_REQUIRED")


async def request(method, path, **kw):
    enabled()
    from app.services.incident_journal import handoff

    with handoff():
        await _request(method, path, **kw)


class EntryTrace:
    """Per-attempt diagnostics only; never consulted for dispatch or recovery."""

    def __init__(self, ticket, *, asset=None, factory=sessions):
        self.ticket = ticket
        self.asset = asset
        self.factory = factory
        self.recheck = None
        self.ref = uuid4().hex
        self.stage = "GATE"
        self.status = None
        self.outcome = "BLOCKED_BEFORE_SUBMISSION"

    async def record(self, stage, outcome, *, client=None):
        async with asyncio.timeout(2), self.factory.begin() as db:
            saved = await db.scalar(
                text("""INSERT INTO paper_entry_diagnostics
                    (ticket,attempt,client_id,stage,outcome,http_status)
                    SELECT id,:ref,client_id,:stage,:outcome,:status
                    FROM paper_validation_tickets WHERE id=:ticket
                    AND (cast(:client AS text) IS NULL OR client_id=:client)
                    RETURNING attempt"""),
                dict(
                    ticket=self.ticket,
                    ref=self.ref,
                    client=client,
                    stage=stage,
                    outcome=outcome,
                    status=self.status,
                ),
            )
            if not saved:
                raise ValueError("ENTRY_DIAGNOSTIC_CORRELATION_FAILED")
        logging.warning("Paper entry: %s trace=%s", outcome, self.ref)

    @asynccontextmanager
    async def observe(self):
        try:
            yield
        except BaseException:
            try:
                await self.record(self.stage, self.outcome)
            except Exception as exc:
                logging.error("Final entry diagnostic unavailable: %s", type(exc).__name__)
            raise
        else:
            await self.record(self.stage, self.outcome)

    def start(self):
        self.stage = "HTTP_NO_RESPONSE"
        self.outcome = "SUBMISSION_OUTCOME_UNKNOWN"

    def response(self, res, order):
        # An error envelope (including a duplicate client ID), proxy status,
        # or bare 2xx cannot establish the disposition of the exact parent.
        if not res.is_success or len(res.content) > 65536:
            return
        try:
            body = res.json()
            if not isinstance(body, dict) or not UUID(body["id"]).int:
                return
            if not self.asset or body.get("asset_id") != self.asset:
                return
            if any(
                body[k] != order[k]
                for k in (
                    "client_order_id",
                    "symbol",
                    "side",
                    "type",
                    "order_class",
                    "time_in_force",
                )
            ):
                return
            if body["extended_hours"] is not False or any(
                D(str(body[k])) != D(str(order[k])) for k in ("qty", "limit_price")
            ):
                return
            status = body["status"]
            if status == "rejected" and D(str(body["filled_qty"])) != 0:
                return
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError):
            return
        if status == "rejected":
            self.outcome = "REJECTED"
        elif status in ("accepted", "pending_new", "new", "partially_filled", "filled"):
            self.outcome = "SUBMITTED_ACKNOWLEDGED"


async def _request(method, path, *, deadline=None, entry_trace=None, recheck=None, **kw):
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=2) as c:
        if entry_trace is not None:
            entry_trace.stage = "FINAL_DEADLINE"
            if deadline is None or datetime.now(UTC) >= deadline:
                raise ValueError("OPEN_HANDOFF_EXPIRED")
            entry_trace.recheck()
            recheck()
            # Fail closed on audit failure. Re-check the volatile inputs after
            # this await, still inside both submission fences.
            await entry_trace.record(
                "FINAL_CHECKS_HANDOFF_INTENT",
                "SUBMISSION_OUTCOME_UNKNOWN",
                client=kw["json"]["client_order_id"],
            )
            entry_trace.recheck()
            recheck()
        if deadline is not None and datetime.now(UTC) >= deadline:
            raise ValueError("OPEN_HANDOFF_EXPIRED")
        if entry_trace is not None:
            entry_trace.start()
        res = await c.request(
            method,
            p.PAPER + "/v2/orders" + path,
            headers={
                "APCA-API-KEY-ID": s.ALPACA_KEY_ID,
                "APCA-API-SECRET-KEY": s.ALPACA_SECRET_KEY,
            },
            **kw,
        )
        if entry_trace is not None:
            entry_trace.stage = "HTTP_RESPONSE"
            entry_trace.status = res.status_code
            entry_trace.response(res, kw["json"])
        res.raise_for_status()


def disposition(o, terms, snap):
    """Corroborate native order IDs and quantities against executions and actual inventory."""
    b = terms["order"]
    asset = b["asset"]
    kids = o.get("legs") or []
    ids = set()
    inventory = sum(D(r["qty"]) for r in snap["positions"] if r["asset_id"] == asset)
    for r in [o, *kids]:
        oid = str(UUID(r["id"]))
        if oid in ids or r["asset_id"] != asset or r["symbol"] != b["symbol"]:
            raise ValueError("NATIVE_ORDER_CONFLICT")
        ids.add(oid)
    if o["side"] != "buy" or any(k["side"] != "sell" for k in kids):
        raise ValueError("NATIVE_ORDER_CONFLICT")
    bought, sold, gross, fills = execution_book([o, *kids], snap["activities"])
    owned = bought - sold
    work = {r["id"] for r in snap["orders"] if r["asset_id"] == asset}
    if owned != inventory or owned < 0 or work - ids or bought > D(b["qty"]):
        raise ValueError("BROKER_POSITION_CONFLICT")
    if "validFrom" in b and any(
        f["activity_type"] == "FILL"
        and f["symbol"] == b["symbol"]
        and p.stamp(f["transaction_time"]) >= p.stamp(b["validFrom"])
        and f["order_id"] not in ids
        for f in snap["activities"]
    ):
        raise ValueError("OWNERSHIP_CONFLICT")
    if kids:
        pair = {k["type"]: k for k in kids}
        if (
            len(kids) != 2
            or set(pair) != {"stop", "limit"}
            or any(
                k["side"] != "sell"
                or k["time_in_force"] != "gtc"
                or k["extended_hours"] is not False
                for k in kids
            )
            or D(pair["limit"]["limit_price"]) != D(b["target"])
            or D(pair["stop"]["stop_price"]) != D(b["stop"])
            or pair["stop"].get("limit_price") is not None
        ):
            raise ValueError("BRACKET_TERMS_CONFLICT")
    terminal = {"filled", "expired", "canceled", "rejected"}
    covered = bool(
        owned
        and o["status"] == "filled"
        and len(kids) == 2
        and work == {k["id"] for k in kids}
        and all(
            k["status"] in {"new", "partially_filled"} and D(k["qty"]) - D(k["filled_qty"]) == owned
            for k in kids
        )
    )
    if owned:
        state = "PROTECTED" if covered else "UNPROTECTED_INCIDENT"
    elif not work and o["status"] in terminal and all(k["status"] in terminal for k in kids):
        state = "CLOSED" if bought else "NO_FILL"
    elif (
        not bought
        and o["id"] in work
        and o["status"] == "new"
        and len(kids) == 2
        and all(k["status"] == "held" for k in kids)
    ):
        state = "UNFILLED_PARENT"
    else:
        state = "RECONCILE"
    fees = (
        settlement(
            dict(
                scope=terms["scope"], desk=terms["desk"], account=terms["native"], id=digest(terms)
            ),
            fills,
            gross,
        )
        if state == "CLOSED"
        else {}
    )
    return dict(
        state=state,
        owned=str(owned),
        covered=str(owned if covered else 0),
        cash=snap["bookedCash"],
        executions=fills,
        grossUsd=str(gross) if state == "CLOSED" else None,
        **fees,
    )


async def recover(t):
    from app.services.validation_order_read import lookup

    n = t["native"]
    i = t["id"]
    desk = t["desk"]
    async with sessions.begin() as db:
        seen = await reconcile(db, desk, n, i)
    o = await lookup(n, t["client_id"])
    if (
        o["id"] != seen["parent"]
        or o["filled_qty"] != seen["filled"]
        or o["status"] != seen["state"]
    ):
        raise ValueError("ORDER_CHANGED_RECONCILE")
    from app.services.validation_exit_recovery import POLICY, timed

    if t["terms"]["order"]["exitPolicy"] == POLICY and (
        D(o["filled_qty"]) or o["status"] in {"canceled", "expired", "rejected", "filled"}
    ):
        await timed(t)
        return
    snap = await account_sample(n)
    receipt = disposition(o, t["terms"], snap)
    async with sessions.begin() as db:
        stmt = text("""insert into paper_validation_order_reads(ticket,evidence,body)
            values(:i,:ref,cast(:b as jsonb)) on conflict do nothing returning evidence""")
        await db.execute(stmt, dict(i=i, ref=digest(receipt), b=json.dumps(receipt)))
        if receipt["state"] == "UNPROTECTED_INCIDENT":
            from sqlalchemy.dialects.postgresql import insert

            from app.models.alert import Alert

            await db.execute(
                insert(Alert)
                .values(
                    id=digest([i, "UNPROTECTED"]),
                    scope=s.gate_scope,
                    account_id=desk,
                    severity="CRITICAL",
                    alert_type="VALIDATION_UNPROTECTED",
                    message="Validation fill requires immediate protection reconciliation.",
                )
                .on_conflict_do_nothing()
            )
        if receipt["state"] != "UNFILLED_PARENT" or (
            datetime.now(UTC) < p.stamp(t["terms"]["order"]["cancelAt"])
            and t["state"] != "PAPER_TEST_PAUSED"
        ):
            return
        ref = digest([i, o["id"], "CANCEL_UNFILLED"])
        won = await db.scalar(stmt, dict(i=i, ref=ref, b=json.dumps(dict(cancelIntent=o["id"]))))
    if won:
        # Only the authorized, still wholly unfilled parent with held children.
        # A fill racing the DELETE can affect the group: next pass must verify coverage.
        fresh = await lookup(n, t["client_id"])
        if (
            fresh["id"] == o["id"]
            and disposition(fresh, t["terms"], await account_sample(n))["state"]
            == "UNFILLED_PARENT"
        ):
            if t["terms"].get("authorizationMode") == "ALT_MOM_STANDING_PAPER_V1":
                from app.services.standing_probe import cancel_parent

                await cancel_parent(engine, t, request, o["id"])
            else:
                raise ValueError("STANDING_INTENT_REQUIRED")


async def cycle():
    if s.PAPER_SUCCESSOR_WORKER:
        enabled()
        from app.services.mechanical_successor_exit import tick

        async with sessions() as db:
            pair = (
                await db.execute(
                    text("""select v.original,v.successor
                from mechanical_pairs_v2 v join mechanical_authority_v2 a using(successor)
                where v.native=:n"""),
                    {"n": s.MOMENTUM_VALIDATION_ACCOUNT_ID},
                )
            ).one_or_none()
        if pair:
            from app.services.mechanical_successor_entry import tick as enter

            await enter(*pair)
            await tick(*pair)
        return
    try:
        await probe_cycle()
    finally:
        if s.MOMENTUM_STANDING_PAPER:
            enabled()
            from app.services.standing_swing import tick

            async with sessions() as db:
                desk = await db.scalar(
                    text("""select desk from standing_sleeves
                    where scope=:s and native=:n"""),
                    dict(s=s.gate_scope, n=s.MOMENTUM_VALIDATION_ACCOUNT_ID),
                )
            if desk:
                await tick(desk, s.MOMENTUM_VALIDATION_ACCOUNT_ID)


async def probe_cycle():
    enabled()
    if s.MOMENTUM_STANDING_PAPER:
        from app.services.standing_probe import compile_once

        # A denied entry (including expiry or disable) must not suppress exit recovery.
        try:
            await compile_once()
        except ValueError as exc:
            logging.info("Standing probe entry unavailable: %s", exc)
    async with sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""select t.*,g.native,g.state,g.baseline from paper_validation_tickets t
            join paper_validation_gates g using(scope,desk) where t.scope=:s and g.native=:n
            and (t.client_id is not null or (not t.revoked and t.expires>now()
            and g.state='PAPER_TEST_READY' and g.activation=t.activation))"""),
                    dict(s=s.gate_scope, n=s.MOMENTUM_VALIDATION_ACCOUNT_ID),
                )
            )
            .mappings()
            .all()
        )
    for t in rows:
        if t["terms"].get("authorizationMode") != "ALT_MOM_STANDING_PAPER_V1":
            continue
        if t["client_id"]:
            try:
                await recover(t)
            except Exception as exc:
                from app.services.validation_exit_recovery import POLICY, mark

                if t["terms"]["order"].get("exitPolicy") == POLICY:
                    await mark(t, dict(state="EXIT_PENDING", reason=type(exc).__name__))
                raise
        elif len(rows) == 1 and t["terms"]["order"]["kind"] == "MECHANICAL":
            gen = None
            quote_deadline = None

            def clock():
                return datetime.now(UTC)

            async def sample():
                nonlocal gen, quote_deadline
                async with sessions() as db:
                    book = await first_entry_book(
                        db,
                        t["desk"],
                        t["native"],
                        t["id"],
                        t["terms"]["order"],
                        t["baseline"],
                        stream=ws.updates,
                    )
                gen = book["streamGeneration"]
                quote_deadline = book["quoteAt"] + timedelta(seconds=10)
                return book

            def stream_check():
                if not ws.updates.connected or ws.updates.generation != gen:
                    raise ValueError("STREAM_CHANGED")

            async def send(cid, terms):
                trace.stage = "FINAL_CALLBACK"
                stream_check()
                deadline = min(p.stamp(terms["expires"]), quote_deadline)
                await request(
                    "POST",
                    "",
                    deadline=deadline,
                    json=wire(cid, terms),
                    entry_trace=trace,
                    recheck=stream_check,
                )

            trace = EntryTrace(t["id"], asset=t["terms"]["order"]["asset"])
            async with trace.observe():
                await dispatch_once(
                    sessions,
                    engine,
                    t["desk"],
                    t["native"],
                    t["id"],
                    sample=sample,
                    send=send,
                    clock=clock,
                    trace=trace,
                )


async def run():
    enabled()
    if s.MOMENTUM_STANDING_PAPER:
        from app.services.standing_worker_identity import verify

        async with sessions() as db:
            await verify(db)

    async def loop(lease=None):
        from app.services.momentum_incident import flush

        while True:
            try:
                if lease is not None:
                    from app.services.dated_trial import BOOT

                    label = (
                        f"pv2:{BOOT}:{ws.updates.generation}"
                        if ws.updates.connected
                        and ws.updates.native == s.MOMENTUM_VALIDATION_ACCOUNT_ID
                        else "pv2:disconnected"
                    )
                    await lease.execute(
                        text("select set_config('application_name',:label,false)"), {"label": label}
                    )
                    await lease.commit()
                await flush(sessions)
                from app.services import dated_trial

                await dated_trial.poll(sessions)
                await cycle()
            except Exception as e:
                logging.error("validation reconciliation required: %s", type(e).__name__)
            await ws.updates.wait(2)

    if s.PAPER_SUCCESSOR_WORKER:
        async with engine.connect() as lease:
            try:
                if not await lease.scalar(
                    text("select pg_try_advisory_lock(hashtextextended(:key,0))"),
                    {"key": "pv2-stream:" + s.MOMENTUM_VALIDATION_ACCOUNT_ID},
                ):
                    raise ValueError("SUCCESSOR_WORKER_ALREADY_RUNNING")
                await lease.commit()
                await asyncio.gather(ws.listen(validation=True), loop(lease))
            finally:
                await lease.invalidate()
    else:
        await asyncio.gather(ws.listen(validation=True), loop())


if __name__ == "__main__":
    asyncio.run(run())
