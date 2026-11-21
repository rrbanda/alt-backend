"""One-share AAPL procedure: mandatory REST evidence and one durable claim per exit action."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID

from sqlalchemy import text

from app.brokers import alpaca_paper as p
from app.brokers import momentum_updates as ws
from app.config import settings
from app.database import async_session_factory as sessions
from app.database import engine
from app.research.decisions import digest
from app.services.fill_evidence import observed_fills
from app.services.momentum_pnl import settlement
from app.services.validation_book import account_sample
from app.services.validation_order_read import lookup
from app.services.validation_timed_exit import POLICY, next_action, window

ACTIONS = ("CANCEL_PAIR", "IOC", "RECOVERY_OCO")
TERMINAL = {"canceled", "expired", "filled", "rejected"}


def exact(order):
    start, cutoff = window(order)
    x = order["timeExit"]
    if order.get("standingPricing") == "ATR14_2R":
        if (
            order["kind"] != "MECHANICAL"
            or order["symbol"] != "AAPL"
            or order["qty"] != 1
            or type(x["allowMarketFallback"]) is not bool
            or x["residual"] != "ONE_ORIGINAL_PRICE_OCO"
            or x["protectDuringPause"] is not True
            or D(x["minPrice"]) != D(order["tick"])
            or p.stamp(x["recoveryUntil"]) != cutoff + timedelta(minutes=5)
        ):
            raise ValueError("STANDING_PROBE_EXIT_INVALID")
        return start, cutoff
    if (
        order["kind"] != "MECHANICAL"
        or order["symbol"] != "AAPL"
        or order["qty"] != 1
        or p.stamp(order["validFrom"]).isoformat() != "2026-11-23T14:45:00+00:00"
        or p.stamp(order["cancelAt"]).isoformat() != "2026-11-23T15:00:00+00:00"
        or (order["limit"], order["stop"], order["target"], order["feeBound"])
        != ("342.56", "339.13", "349.42", "0.10")
        or x["minPrice"] != order["stop"]
        or x["residual"] != "ONE_ORIGINAL_PRICE_OCO"
        or x["protectDuringPause"] is not True
        or not cutoff <= p.stamp(x["recoveryUntil"]) <= cutoff + timedelta(minutes=5)
    ):
        raise ValueError("EXACT_RESIDUAL_POLICY_REQUIRED")
    return start, cutoff


def ref(ticket, kind):
    return digest([POLICY, ticket, kind])


def action(ticket, kind, legs):
    return dict(kind=kind, client="vx-" + ref(ticket, kind)[:40], legs=legs)


def classify(t, parent, snap, claims, native, clock, q, trade, now):
    """Return disposition and at most one permitted next action; never substitute sale prices."""
    terms = t["terms"]
    b = terms["order"]
    start, cutoff = exact(b)
    i = t["id"]
    if (
        digest(terms) != i
        or t["client_id"] != "pv-" + i[:40]
        or terms["native"] != snap["native"]
        or terms["desk"] != t["desk"]
        or terms["scope"] != settings.gate_scope
        or terms["generation"] != t["generation"]
        or parent["client_order_id"] != t["client_id"]
    ):
        raise ValueError("EXIT_SCOPE_MISMATCH")
    kids = parent.get("legs") or []
    if (
        parent["side"] != "buy"
        or parent["type"] != "limit"
        or parent["order_class"] != "bracket"
        or parent["time_in_force"] != "gtc"
        or parent["extended_hours"] is not False
        or D(parent["qty"]) != 1
        or D(parent["limit_price"]) != D(b["limit"])
    ):
        raise ValueError("PARENT_TERMS_CHANGED")
    if len(kids) != 2 or {k["type"] for k in kids} != {"limit", "stop"}:
        # Brokers may return a terminal zero-fill parent without contingent children.
        if (
            not kids
            and not claims
            and parent["status"] in TERMINAL - {"filled"}
            and D(parent["filled_qty"]) == 0
        ):
            from app.validation_worker import disposition

            return disposition(parent, terms, snap), None
        raise ValueError("MISSING_ORIGINAL_LEGS")
    tp, sl = sorted(kids, key=lambda k: k["type"])
    legs = [tp["id"], sl["id"]]

    def pair(a, z):
        if (
            a["type"] != "limit"
            or z["type"] != "stop"
            or D(a["limit_price"]) != D(b["target"])
            or D(z["stop_price"]) != D(b["stop"])
            or z.get("limit_price") is not None
            or any(r["time_in_force"] != "gtc" or r["side"] != "sell" for r in (a, z))
        ):
            raise ValueError("PROTECTIVE_TERMS_CHANGED")

    pair(tp, sl)
    standing = b.get("standingPricing") == "ATR14_2R"
    fallback = standing and b["timeExit"]["allowMarketFallback"] is True
    for k, v in claims.items():
        compare = v
        if standing and k == "IOC":
            if D(v["floor"]) <= 0:
                raise ValueError("IOC_FLOOR_INVALID")
            compare = {f: j for f, j in v.items() if f != "floor"}
        if (k not in ACTIONS and not (k == "MARKET" and fallback)) or compare != action(i, k, legs):
            raise ValueError("CLAIM_ANCESTRY_CHANGED")
    if (
        "IOC" in claims
        and "CANCEL_PAIR" not in claims
        or "RECOVERY_OCO" in claims
        and "IOC" not in claims
    ):
        raise ValueError("CLAIM_LINEAGE_MISSING")
    if set(native) != set(claims) - {"CANCEL_PAIR"}:
        raise ValueError("UNKNOWN_IN_FLIGHT")
    orders = [parent, tp, sl]
    ioc = native.get("IOC")
    oco = native.get("RECOVERY_OCO")
    market = native.get("MARKET")
    if ("MARKET" in claims and ("IOC" not in claims or "RECOVERY_OCO" in claims)) or (
        fallback and oco
    ):
        raise ValueError("CONFLICTING_RESIDUAL_AUTHORITY")
    if ioc:
        if (
            ioc["client_order_id"] != claims["IOC"]["client"]
            or ioc["side"] != "sell"
            or ioc["type"] != "limit"
            or ioc["time_in_force"] != "ioc"
            or ioc.get("legs")
            or D(ioc["limit_price"])
            != D(claims["IOC"]["floor"] if standing else b["timeExit"]["minPrice"])
            or ioc.get("order_class") not in ("", "simple")
        ):
            raise ValueError("IOC_TERMS_CHANGED")
        orders.append(ioc)
    if market:
        if (
            market["client_order_id"] != claims["MARKET"]["client"]
            or market["side"] != "sell"
            or market["type"] != "market"
            or market["time_in_force"] != "day"
            or market.get("legs")
            or market.get("order_class") not in ("", "simple")
        ):
            raise ValueError("MARKET_TERMS_CHANGED")
        orders.append(market)
    if oco:
        if (
            oco["client_order_id"] != claims["RECOVERY_OCO"]["client"]
            or oco["order_class"] != "oco"
            or len(oco.get("legs") or []) != 1
        ):
            raise ValueError("RECOVERY_OCO_UNVERIFIED")
        pair(oco, oco["legs"][0])
        orders.extend([oco, *oco["legs"]])
    ids = {str(UUID(r["id"])) for r in orders}
    if len(ids) != len(orders):
        raise ValueError("DUPLICATE_NATIVE_ID")
    owned = sum(D(r["qty"]) for r in snap["positions"] if r["asset_id"] == b["asset"])
    open_ids = {
        r["id"] for r in snap["orders"] if r["asset_id"] == b["asset"] or r["symbol"] == b["symbol"]
    }
    fills = {}
    gross = D(0)
    for r in orders:
        if (
            r["symbol"] != b["symbol"]
            or r["asset_id"] != b["asset"]
            or r["extended_hours"] is not False
            or D(r["qty"]) != 1
            or not 0 <= D(r["filled_qty"]) <= 1
        ):
            raise ValueError("NATIVE_QUANTITY_OR_BINDING_CHANGED")
        if (r["status"] == "filled" and D(r["filled_qty"]) != 1) or (
            r["status"] in {"held", "new", "rejected"} and D(r["filled_qty"]) != 0
        ):
            raise ValueError("CONFLICTING_NATIVE_STATUS")
        records = [
            f
            for f in snap["activities"]
            if f.get("order_id") == r["id"] and f["activity_type"] == "FILL"
        ]
        if D(r["filled_qty"]) or records:
            if observed_fills(r, records)[-1]:
                raise ValueError("FILL_HISTORY_INCOMPLETE")
            for f in records:
                if f["id"] in fills:
                    raise ValueError("DUPLICATE_FILL")
                fills[f["id"]] = digest([r["id"], f["qty"], f["price"], f["transaction_time"]])
                gross += D(f["qty"]) * D(f["price"]) * (1 if f["side"] == "sell" else -1)
    bought = D(parent["filled_qty"])
    sold = sum(D(r["filled_qty"]) for r in orders[1:])
    if (
        owned != bought - sold
        or open_ids - ids
        or any(
            f["symbol"] == b["symbol"]
            and p.stamp(f["transaction_time"]) >= p.stamp(b["validFrom"])
            and f["order_id"] not in ids
            for f in snap["activities"]
            if f["activity_type"] == "FILL"
        )
    ):
        raise ValueError("OWNERSHIP_CONFLICT")
    receipt = dict(
        owned=str(owned),
        cash=snap["bookedCash"],
        executions=fills,
        nativeIds=sorted(ids),
        covered="0",
    )
    if standing:
        receipt["brokerProof"] = dict(
            source="ALPACA_REST_ACTIVITY_V1",
            account=t["native"],
            ticket=i,
            grant=terms["activation"],
            sampledAt=snap["start"].isoformat(),
            parent=parent["id"],
            client=parent["client_order_id"],
            originalChildren=legs,
            openIds=sorted(open_ids),
            orders=[
                dict(
                    native=r["id"],
                    role=(
                        "entry"
                        if r is parent
                        else "target"
                        if r is tp
                        else "stop"
                        if r is sl
                        else "ioc"
                        if r is ioc
                        else "market"
                        if r is market
                        else "ocoTarget"
                        if r is oco
                        else "ocoStop"
                    ),
                    client=r.get("client_order_id"),
                    side=r["side"],
                    qty=str(r["qty"]),
                    filled=str(r["filled_qty"]),
                    state=r["status"],
                )
                for r in orders
            ],
        )

    def out(state, k=None):
        return receipt | dict(state=state), action(i, k, legs) if k else None

    if not owned and not open_ids and all(r["status"] in TERMINAL for r in orders):
        if not bought:
            return out("NO_FILL")
        fees = settlement(
            dict(scope=terms["scope"], desk=t["desk"], account=terms["native"], id=i), fills, gross
        )
        if standing and b.get("underwriting", {}).get("accountFeePlan") == "UNVERIFIED":
            from app.services.aapl_public_reserve import posted_daily

            posted = posted_daily(snap["activities"], fills)
            receipt.update(
                paperPostings=posted, estimatedReserveUsd=b["feeBound"], accountFeePlan="UNVERIFIED"
            )
            if (
                posted["postedFeesToDateUsd"] is None
                or fees["feesUsd"] is None
                or D(posted["postedFeesToDateUsd"]) != D(fees["feesUsd"])
            ):
                fees = dict(realizedNetUsd=None, feesUsd=None, feeEvidenceRef=None)
        receipt.update(fees, grossUsd=str(gross))
        return out(
            "CLOSED_RECONCILED" if fees["realizedNetUsd"] is not None else "FLAT_FEES_PENDING"
        )
    originals_dead = parent["status"] == "filled" and all(
        r["status"] in {"canceled", "expired"} and not D(r["filled_qty"]) for r in kids
    )
    if market:
        return out("EXIT_PENDING")
    if oco:
        if (
            originals_dead
            and ioc["status"] in {"expired", "canceled"}
            and not D(ioc["filled_qty"])
            and owned == 1
            and all(k["status"] == "new" and D(k["filled_qty"]) == 0 for k in (oco, oco["legs"][0]))
            and open_ids == {oco["id"], oco["legs"][0]["id"]}
        ):
            receipt["covered"] = "1"
            return out("PROTECTED_OPEN")
        return out("EXIT_PENDING")
    if ioc:
        if (
            not originals_dead
            or owned != 1
            or open_ids
            or ioc["status"] not in {"expired", "canceled"}
            or D(ioc["filled_qty"])
            or not start <= now < p.stamp(b["timeExit"]["recoveryUntil"])
            or not clock["is_open"]
            or not timedelta(0) <= now - p.stamp(clock["timestamp"]) <= timedelta(seconds=5)
        ):
            return out("EXIT_PENDING")
        if not q or not trade:
            return out("EXIT_PENDING")
        if fallback:
            if (
                now < cutoff
                and timedelta(0) <= now - p.stamp(q["t"]) <= timedelta(seconds=10)
                and q.get("c") == ["R"]
                and q.get("bx") == "V"
                and q.get("ax") == "V"
                and D(str(q["bs"])) >= 1
                and D(str(q["as"])) >= 1
                and 0 < D(str(q["bp"])) <= D(str(q["ap"]))
            ):
                return out("EXIT_PENDING", "MARKET")
            return out("EXIT_PENDING")
        if (
            not all(
                timedelta(0) <= now - p.stamp(v["t"]) <= timedelta(seconds=10) for v in (q, trade)
            )
            or q.get("c") != ["R"]
            or q.get("bx") != "V"
            or q.get("ax") != "V"
            or trade.get("x") != "V"
            or min(D(str(q[k])) for k in ("bs", "as")) < 1
            or not D(b["stop"]) + D(".01") <= min(D(str(trade["p"])), D(str(q["bp"])))
            or not D(str(q["bp"])) <= D(str(q["ap"])) < D(b["target"])
        ):
            receipt["incident"] = "OCO_MARKET_INVALID"
            return out("EXIT_PENDING")
        return out("EXIT_PENDING", "RECOVERY_OCO")
    from app.validation_worker import disposition

    base = disposition(parent, terms, snap)
    if standing:
        base = receipt | base
    decision = next_action(
        b, parent, base, open_ids, {"cancel": legs} if claims else {}, clock, q, now
    )
    if decision in {"CANCEL_PAIR", "CLOSE"}:
        cmd = action(i, "IOC" if decision == "CLOSE" else decision, legs)
        if standing and decision == "CLOSE":
            from app.services.standing_probe import ioc_price

            cmd["floor"] = ioc_price(q["bp"], b["tick"])
        return base, cmd
    if claims and owned and base["state"] != "PROTECTED":
        return out("EXIT_PENDING")
    return base, None


async def mark(t, body, *, key=None):
    from sqlalchemy.dialects.postgresql import insert

    from app.models.alert import Alert

    async with sessions.begin() as db:
        won = await db.scalar(
            text("""insert into paper_validation_order_reads(ticket,evidence,body)
           values(:i,:ref,cast(:b as jsonb)) on conflict do nothing returning evidence"""),
            dict(i=t["id"], ref=key or digest(body), b=json.dumps(body)),
        )
        if t["terms"].get("authorizationMode") == "ALT_MOM_STANDING_PAPER_V1" and "state" in body:
            from app.services.momentum_pnl import overrun

            posted = body.get("paperPostings") or {}
            if posted.get("postingRefs"):
                await overrun(
                    db,
                    t["terms"]["scope"],
                    t["desk"],
                    t["id"],
                    t["terms"]["order"]["feeBound"],
                    posted["postedFeesToDateUsd"],
                    digest(posted["postingRefs"]),
                )

            await overrun(
                db,
                t["terms"]["scope"],
                t["desk"],
                t["id"],
                t["terms"]["order"]["feeBound"],
                body.get("feesUsd"),
                body.get("feeEvidenceRef"),
            )
            await db.execute(
                text("""insert into standing_probe_samples(ticket,body)
                                     values(:i,cast(:b as jsonb))"""),
                dict(i=t["id"], b=json.dumps(body)),
            )
        if body.get("state") in {"EXIT_PENDING", "UNPROTECTED_INCIDENT", "RECONCILE"}:
            await db.execute(
                insert(Alert)
                .values(
                    id=digest([t["id"], "TIMED_EXIT_PENDING"]),
                    scope=settings.gate_scope,
                    account_id=t["desk"],
                    severity="CRITICAL",
                    alert_type="EXIT_PENDING",
                    message="AAPL exit unresolved. Reconcile broker state; block new exposure.",
                )
                .on_conflict_do_nothing()
            )
            await db.execute(
                text("""update paper_validation_gates set state='PAPER_TEST_PAUSED'
                 where scope=:s and desk=:d and state='PAPER_TEST_RUNNING'"""),
                dict(s=settings.gate_scope, d=t["desk"]),
            )
        if body.get("state") in {"CLOSED_RECONCILED", "NO_FILL"}:
            await db.execute(
                text("""update paper_validation_gates set state='DISABLED'
                where scope=:s and desk=:d and activation=:a"""),
                dict(s=settings.gate_scope, d=t["desk"], a=t["activation"]),
            )
        return won


async def load_claims(t):
    async with sessions() as db:
        rows = await db.scalars(
            text("""select body from paper_validation_order_reads where ticket=:i
             and body->>'kind' in ('CANCEL_PAIR','IOC','RECOVERY_OCO','MARKET')"""),
            dict(i=t["id"]),
        )
        return {r["kind"]: r for r in rows}


async def sample(t, claims):
    n = t["native"]
    b = t["terms"]["order"]
    o = await lookup(n, t["client_id"])
    observed = {k: await lookup(n, v["client"]) for k, v in claims.items() if k != "CANCEL_PAIR"}
    snap = await account_sample(n)
    clk = await p.read("/clock")
    q = trade = None
    if clk["is_open"] and window(b)[0] <= datetime.now(UTC) < p.stamp(
        b["timeExit"]["recoveryUntil"]
    ):
        qrow = await p.read("/stocks/AAPL/quotes/latest", dict(feed="iex"), market=True)
        if qrow.get("symbol") == "AAPL":
            q = qrow["quote"]
        if "IOC" in claims and "RECOVERY_OCO" not in claims:
            tr = await p.read("/stocks/AAPL/trades/latest", dict(feed="iex"), market=True)
            if tr.get("symbol") == "AAPL":
                trade = tr["trade"]
    return o, snap, observed, clk, q, trade


async def timed(t, *, read_sample=sample, clock=lambda: datetime.now(UTC)):
    from app.validation_worker import request

    i = t["id"]
    terms = t["terms"]
    b = terms["order"]
    try:
        claims = await load_claims(t)

        def evaluate(data):
            o, snap, native, clk, q, tr = data
            if clock() - snap["start"] > timedelta(seconds=5):
                raise ValueError("STALE_EXIT_SAMPLE")
            return classify(t, o, snap, claims, native, clk, q, tr, clock())

        receipt, cmd = evaluate(await read_sample(t, claims))
        if not cmd:
            await mark(t, receipt)
            return receipt
        if cmd["kind"] == "RECOVERY_OCO":
            async with sessions() as db:
                blocked = await db.scalar(
                    text("""select exists(select 1 from paper_validation_order_reads
                   where ticket=:i and body->>'incident'='OCO_MARKET_INVALID')"""),
                    dict(i=i),
                )
            if blocked:
                await mark(t, dict(state="EXIT_PENDING", incident="OCO_MARKET_INVALID"))
                return
        if not ws.updates.connected or ws.updates.native != t["native"]:
            raise ValueError("EXIT_STREAM_UNAVAILABLE")
        gen = ws.updates.generation
        k = cmd["kind"]
        if not await mark(t, cmd, key=ref(i, k)):
            return
        # A competing process now sees a consumed claim and does lookup only.
        data = await read_sample(t, claims)
        async with engine.connect() as cx:
            try:
                await cx.execute(
                    text("select pg_advisory_lock(hashtextextended('pv-submit:'||:s,0))"),
                    dict(s=settings.gate_scope),
                )
                await cx.commit()
                row = (
                    (
                        await cx.execute(
                            text("""select t.revoked,t.terms,g.native,g.activation,g.state,
                    g.generation,coalesce(e.generation,0) as epoch,ig.gate_status,
                    exists(select 1 from paper_validation_stop_recovery r where r.ticket=t.id
                    and r.generation=e.generation and r.client_id=t.client_id) as carried
                    from paper_validation_tickets t join paper_validation_gates g using(scope,desk)
                    join trading_gates ig on t.scope=ig.environment||':'||ig.installation_id
                    left join paper_validation_epochs e on e.scope=t.scope
                    where t.id=:i and t.scope=:s and t.desk=:d and t.client_id=:cid"""),
                            dict(i=i, s=settings.gate_scope, d=t["desk"], cid=t["client_id"]),
                        )
                    )
                    .mappings()
                    .one()
                )
                await cx.commit()
                if terms.get("authorizationMode") == "ALT_MOM_STANDING_PAPER_V1":
                    from sqlalchemy.ext.asyncio import AsyncSession

                    from app.services.standing_probe import check as standing_check

                    async with AsyncSession(bind=cx) as db:
                        await standing_check(db, t["desk"], t["native"], i, entry=False)
                        await db.commit()
                elif "authorizationMode" in terms or settings.MOMENTUM_PAPER_AUTO:
                    from sqlalchemy.ext.asyncio import AsyncSession

                    from app.services.paper_auto import check

                    async with AsyncSession(bind=cx) as db:
                        await check(db, t["desk"], t["native"], i, lock=False)
                        await db.commit()
                if (
                    row["native"] != settings.MOMENTUM_VALIDATION_ACCOUNT_ID
                    or row["native"] != t["native"]
                    or row["revoked"]
                    or digest(row["terms"]) != i
                    or row["activation"] != terms["activation"]
                    or row["generation"] != terms["generation"]
                    or row["gate_status"] != "FROZEN"
                    or not (
                        (
                            row["epoch"] == terms["generation"]
                            and row["state"] == "PAPER_TEST_RUNNING"
                        )
                        or (
                            k == "RECOVERY_OCO"
                            and row["state"] == "PAPER_TEST_PAUSED"
                            and (row["epoch"] == terms["generation"] or row["carried"])
                        )
                    )
                    or evaluate(data)[1] != cmd
                    or ws.updates.generation != gen
                    or not ws.updates.connected
                ):
                    raise ValueError("EXIT_HANDOFF_INVALIDATED")
                async with asyncio.timeout(3):
                    if k == "CANCEL_PAIR":
                        await request("DELETE", "/" + str(UUID(cmd["legs"][0])))
                    else:
                        w = dict(
                            symbol="AAPL",
                            side="sell",
                            qty="1",
                            type="limit",
                            extended_hours=False,
                            client_order_id=cmd["client"],
                        )
                        if k == "IOC":
                            w.update(
                                time_in_force="ioc",
                                limit_price=cmd.get("floor", b["timeExit"]["minPrice"]),
                            )
                        elif k == "MARKET":
                            w.update(type="market", time_in_force="day")
                        else:
                            w.update(
                                time_in_force="gtc",
                                order_class="oco",
                                take_profit=dict(limit_price=b["target"]),
                                stop_loss=dict(stop_price=b["stop"]),
                            )
                        await request("POST", "", json=w)
            finally:
                await cx.invalidate()
    except Exception as e:
        await mark(t, dict(state="EXIT_PENDING", reason=type(e).__name__))
        raise
