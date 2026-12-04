"""AR-002/003 independent, single-use, regular-session SPY Paper ticket."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR
from decimal import Decimal as D
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.brokers import alpaca_paper as p
from app.brokers.mechanical_reader import ReceiptReader
from app.config import settings as s
from app.database import async_session_factory as sessions
from app.database import engine
from app.models.alert import Alert
from app.research.alt_mom import ET
from app.research.decisions import digest
from app.services.mechanical_fence import fence
from app.services.mechanical_history import execution_book
from app.services.standing_grant import pinned, require_control_login
from app.services.standing_worker_identity import verify
from app.services.validation_book import account_sample, no_competing_reservations
from app.validation_worker import enabled, request


def now() -> datetime:
    return datetime.now(UTC)


terminal = {"filled", "expired", "canceled", "rejected"}
BOUNDED = "SPY_SINGLE_BOUNDED_V2"
DATES = ("2026-11-24", "2026-11-25")


async def binding(db, desk, n):
    if not n.endswith("7e7f"):
        raise ValueError("SMOKE_ACCOUNT_CHANGED")
    await pinned(db, s.gate_scope, desk, n)
    await no_competing_reservations(db, desk, n)
    old, client, order = (
        await db.execute(
            text("""select t.id,t.client_id,t.terms->'order' from standing_probes p
      join paper_validation_tickets t on t.id=p.ticket join standing_grants g on g.id=p.grant_id
      join paper_validation_handoff_status h on h.id=t.id
      where p.native=:n and t.desk=:d and t.scope=:s and g.term='DATED_MECHANICAL_PREFLIGHT_V1'
      and h.handoff_status='UNKNOWN_IN_FLIGHT'"""),
            dict(n=n, d=desk, s=s.gate_scope),
        )
    ).one()
    if await db.scalar(
        text("""select exists(select 1 from alerts where scope=:s and severity='CRITICAL'
       and (acknowledged_at is null) and alert_type<>'EXTERNAL_UNPROTECTED'
       and not(id=:old and alert_type='EXIT_PENDING'))
       or exists(select 1 from mechanical_authority_v2)
       or exists(select 1 from standing_grants where native=:n and disabled_at is null and (expires is null or expires>now()))"""),  # noqa: E501
        dict(s=s.gate_scope, n=n, old=digest([old, "TIMED_EXIT_PENDING"])),
    ):
        raise ValueError("OTHER_GRANT_OR_INCIDENT")
    return old, client, order


async def validate(db, desk, n):
    old, client, order = await binding(db, desk, n)
    reader = ReceiptReader()
    try:
        if await reader.parent(client) is not None:
            raise ValueError("ORIGINAL_ORDER_IDENTIFIED")
    finally:
        await reader.close()
    book = await account_sample(n)
    if (
        not book["reconciled"]
        or book["openOrderIds"]
        or [(x["symbol"], D(x["qty"]), x["side"]) for x in book["positions"]]
        != [("AMZN", D(74), "long")]
        or D(book["availableCash"]) < 1001 + D(order["limit"]) + D(order["feeBound"])
    ):
        raise ValueError("SMOKE_BOOK_OR_RESERVE_CHANGED")
    clk = await p.read("/clock")
    local = p.stamp(clk["timestamp"]).astimezone(ET)
    day = local.date().isoformat()
    cal = await p.read("/calendar", dict(start=day, end=day), shape=list)
    if len(cal) != 1 or cal[0]["date"] != day:
        raise ValueError("BROKER_SESSION_UNCONFIRMED")
    opening, closing = [
        datetime.fromisoformat(day + "T" + cal[0][k]).replace(tzinfo=ET) for k in ("open", "close")
    ]
    if not opening <= local < closing or closing != p.stamp(clk["next_close"]):
        raise ValueError("BROKER_SESSION_UNCONFIRMED")
    if await p.read(
        "/orders",
        dict(
            status="all",
            after=local.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
            limit=500,
        ),
        shape=list,
    ):
        raise ValueError("SESSION_ORDER_HISTORY_CHANGED")
    asset = await p.read("/assets/SPY")
    if (
        asset["symbol"] != "SPY"
        or asset["class"] != "us_equity"
        or asset["status"] != "active"
        or asset["tradable"] is not True
    ):
        raise ValueError("ASSET_CHANGED")
    q = await p.read("/stocks/SPY/quotes/latest", dict(feed="iex"), market=True)
    at = now()
    v = q["quote"]
    bid, ask = D(str(v["bp"])), D(str(v["ap"]))
    if (
        not clk["is_open"]
        or at.astimezone(ET).date() != local.date()
        or not opening <= p.stamp(v["t"]) < closing
        or not timedelta(0) <= at - p.stamp(clk["timestamp"]) <= timedelta(seconds=5)
        or p.stamp(clk["next_close"]) - at < timedelta(minutes=5)
        or q["symbol"] != "SPY"
        or not timedelta(0) <= at - p.stamp(v["t"]) <= timedelta(seconds=5)
        or v.get("c") != ["R"]
        or (v.get("bx"), v.get("ax")) != ("V", "V")
        or min(D(str(v[k])) for k in ("bs", "as")) < 1
        or not 0 < bid <= ask
        or 2 * (ask - bid) > (bid + ask) * D(".0015")
        or at - book["start"] > timedelta(seconds=5)
    ):
        raise ValueError("QUOTE_OR_BOOK_NOT_ELIGIBLE")
    return old, str(UUID(asset["id"])), ask, book, p.stamp(v["t"]), p.stamp(clk["next_close"])


def prices(ask):
    limit = min(D(1000), (ask * D("1.001")).quantize(D(".01"), rounding=ROUND_FLOOR))
    if ask > limit:
        raise ValueError("NOTIONAL_LIMIT")
    return (
        limit,
        (limit * D(".99")).quantize(D(".01"), rounding=ROUND_CEILING),
        (limit * D("1.01")).quantize(D(".01"), rounding=ROUND_CEILING),
    )


async def policy(db, desk):
    """Immutable bounds; neither the review nor the grant contains an executable price."""
    await require_control_login(db)
    n = s.MOMENTUM_VALIDATION_ACCOUNT_ID
    old, _, _ = await binding(db, desk, n)
    await p.identity(n)
    asset = await p.read("/assets/SPY")
    if (asset["symbol"], asset["class"], asset["status"], asset["tradable"]) != (
        "SPY",
        "us_equity",
        "active",
        True,
    ):
        raise ValueError("ASSET_CHANGED")
    calendar = await p.read("/calendar", dict(start=DATES[0], end=DATES[-1]), shape=list)
    if tuple(x["date"] for x in calendar) != DATES:
        raise ValueError("POLICY_CALENDAR_CHANGED")
    windows = []
    for x in calendar:
        start, close = [
            datetime.fromisoformat(x["date"] + "T" + x[k]).replace(tzinfo=ET)
            for k in ("open", "close")
        ]
        if start.strftime("%H:%M") != "09:30" or not start + timedelta(
            minutes=5
        ) < close <= start.replace(hour=16, minute=0):
            raise ValueError("POLICY_CALENDAR_CHANGED")
        windows.append([start.isoformat(), (close - timedelta(minutes=5)).isoformat()])
    if now() >= p.stamp(windows[-1][1]):
        raise ValueError("POLICY_EXPIRED")
    return dict(
        profile=BOUNDED,
        native=n,
        scope=s.gate_scope,
        desk=desk,
        original=old,
        asset=str(UUID(asset["id"])),
        image=s.PAPER_EXECUTOR_IMAGE,
        symbol="SPY",
        side="buy",
        qty=1,
        maxLimit="1000",
        maxRisk="10",
        limitAskMultiplier="1.001",
        maxLimitAskMultiplier="1.002",
        maxSpreadFraction=".0015",
        stopMultiplier=".99",
        targetMultiplier="1.01",
        tif="gtc",
        orderClass="bracket",
        cancelSeconds=120,
        forcedExit=False,
        incident="HALT_AND_ALERT",
        invalidatesZeroOrderClose=True,
        windows=windows,
        expires=windows[-1][1],
    )


def window(b, at):
    return next(
        ((p.stamp(lo), p.stamp(hi)) for lo, hi in b["windows"] if p.stamp(lo) <= at < p.stamp(hi)),
        None,
    )


async def resolve(db, b):
    old, asset, ask, book, q, close = await validate(db, b["desk"], b["native"])
    slot = window(b, now())
    if (
        not slot
        or old != b["original"]
        or asset != b["asset"]
        or not slot[0] <= q < slot[1]
        or slot[1] != close - timedelta(minutes=5)
    ):
        raise ValueError("OUTSIDE_APPROVED_SESSION")
    price, stop, target = prices(ask)
    if (
        not 0 < stop < price < target
        or price > D(b["maxLimit"])
        or price - stop > D(b["maxRisk"])
        or price > ask * D("1.002")
    ):
        raise ValueError("OUTSIDE_APPROVED_BOUNDS")
    return (
        dict(
            limit=str(price),
            stop=str(stop),
            target=str(target),
            cash=book["bookedCash"],
            quoteAt=q.isoformat(),
        ),
        min(slot[1], q + timedelta(seconds=5), book["start"] + timedelta(seconds=5)),
    )


async def terms(db, desk):
    await require_control_login(db)
    n = s.MOMENTUM_VALIDATION_ACCOUNT_ID
    old, asset, ask, book, q, close = await validate(db, desk, n)
    px, stop, target = prices(ask)
    return dict(
        profile="SPY_SINGLE_NATIVE_V1",
        scope=s.gate_scope,
        native=n,
        desk=desk,
        original=old,
        asset=asset,
        image=s.PAPER_EXECUTOR_IMAGE,
        symbol="SPY",
        qty=1,
        side="buy",
        limit=str(px),
        stop=str(stop),
        target=str(target),
        cancelSeconds=120,
        incident="HALT_AND_ALERT",
        invalidatesZeroOrderClose=True,
        forcedExit=False,
        orderClass="bracket",
        tif="gtc",
        quoteAt=q.isoformat(),
        session=q.astimezone(ET).date().isoformat(),
        expires=min(now() + timedelta(minutes=5), close - timedelta(minutes=5)).isoformat(),
        cash=book["bookedCash"],
    )


async def check(db, b):
    old, asset, ask, book, q, close = await validate(db, b["desk"], b["native"])
    px, stop, target = map(D, (b["limit"], b["stop"], b["target"]))
    if (
        old != b["original"]
        or asset != b["asset"]
        or b["scope"] != s.gate_scope
        or b["native"] != s.MOMENTUM_VALIDATION_ACCOUNT_ID
        or b["image"] != s.PAPER_EXECUTOR_IMAGE
        or not b["session"]
        == q.astimezone(ET).date().isoformat()
        == p.stamp(b["quoteAt"]).astimezone(ET).date().isoformat()
        or p.stamp(b["expires"]) > close - timedelta(minutes=5)
        or b["profile"] != "SPY_SINGLE_NATIVE_V1"
        or b["symbol"] != "SPY"
        or b["qty"] != 1
        or b["side"] != "buy"
        or b["incident"] != "HALT_AND_ALERT"
        or b["forcedExit"] is not False
        or b["invalidatesZeroOrderClose"] is not True
        or b["cancelSeconds"] != 120
        or b["tif"] != "gtc"
        or b["orderClass"] != "bracket"
        or now() >= p.stamp(b["expires"])
        or p.stamp(b["expires"]) - p.stamp(b["quoteAt"]) > timedelta(minutes=6)
        or book["bookedCash"] != b["cash"]
        or not ask <= px <= min(D(1000), ask * D("1.002"))
        or stop != (px * D(".99")).quantize(D(".01"), rounding=ROUND_CEILING)
        or target != (px * D("1.01")).quantize(D(".01"), rounding=ROUND_CEILING)
    ):
        raise ValueError("REVIEW_PRICE_OR_BINDING_EXPIRED")
    return min(
        q + timedelta(seconds=5), book["start"] + timedelta(seconds=5), p.stamp(b["expires"])
    )


async def approve(db, b, ref):
    await require_control_login(db)
    if digest(b) != ref:
        raise ValueError("SMOKE_DIGEST_CHANGED")
    await fence(db, b["scope"], b["native"], b["asset"])
    if b.get("profile") == BOUNDED:
        if b != await policy(db, b["desk"]):
            raise ValueError("POLICY_BINDING_CHANGED")
    else:
        await check(db, b)
    await db.execute(
        text("insert into spy_smoke_approval(native,ref,body) values(:n,:r,cast(:b as jsonb))"),
        dict(n=b["native"], r=ref, b=json.dumps(b)),
    )


async def event(db, ref, key, body):
    return await db.scalar(
        text("""insert into spy_smoke_events(ref,event,body) values(:r,:k,cast(:b as jsonb))
        on conflict do nothing returning at"""),
        dict(r=ref, k=key, b=json.dumps(body)),
    )


async def notice(db, ref, b, kind, message):
    await db.execute(
        insert(Alert)
        .values(
            id=digest([ref, "SPY_NOTICE", kind]),
            scope=b["scope"],
            account_id=b["desk"],
            alert_type="SPY_SMOKE_" + kind,
            severity="INFO",
            message=message,
        )
        .on_conflict_do_nothing()
    )


async def child_reads(reader, parent):
    if not parent or parent.get("status") != "filled":
        return []
    legs = parent.get("legs") or []
    if len(legs) != 2:
        return []
    return [await reader.order(x["id"]) for x in legs]


def observation(b, cid, parent, book, independent=()):
    pos = [x for x in book["positions"] if x["symbol"] == "SPY" or x["asset_id"] == b["asset"]]
    if (
        any(x["asset_id"] != b["asset"] or x["symbol"] != "SPY" or x["side"] != "long" for x in pos)
        or len(pos) > 1
    ):
        raise ValueError("SPY_INVENTORY_CONFLICT")
    owned = sum(D(x["qty"]) for x in pos)
    working = {
        x["id"]: x for x in book["orders"] if x["symbol"] == "SPY" or x["asset_id"] == b["asset"]
    }
    if parent is None:
        if owned or working:
            raise ValueError("UNATTRIBUTED_SPY_EXPOSURE")
        return dict(state="UNKNOWN", owned="0")
    if (
        parent["client_order_id"] != cid
        or parent["order_class"] != "bracket"
        or parent["type"] != "limit"
        or parent["side"] != "buy"
        or D(parent["limit_price"]) != D(b["limit"])
    ):
        raise ValueError("SPY_PARENT_MISMATCH")
    kids = parent.get("legs") or []
    rows = [parent, *kids]
    for o in rows:
        if (
            str(UUID(o["id"])) != o["id"]
            or o["asset_id"] != b["asset"]
            or o["symbol"] != "SPY"
            or D(o["qty"]) != 1
            or not 0 <= D(o["filled_qty"]) <= 1
            or o["time_in_force"] != "gtc"
            or o["extended_hours"] is not False
        ):
            raise ValueError("SPY_ORDER_TERMS_CHANGED")
        if o["id"] in working and any(
            o[k] != working[o["id"]].get(k)
            for k in ("status", "qty", "filled_qty", "side", "asset_id", "symbol", "type")
        ):
            raise ValueError("SPY_WORKING_ORDER_CHANGED")
    ids = {o["id"] for o in rows}
    if working.keys() - ids or any(
        x.get("symbol") == "SPY"
        and x["activity_type"] == "FILL"
        and p.stamp(x["transaction_time"]) >= p.stamp(b["quoteAt"])
        and x.get("order_id") not in ids
        for x in book["activities"]
    ):
        raise ValueError("FOREIGN_SPY_ORDER_OR_FILL")
    buy, sell, flow, fills = execution_book(rows, book["activities"])
    if buy - sell != owned or not 0 <= sell <= buy <= 1:
        raise ValueError("SPY_FILL_INVENTORY_CONFLICT")
    pair = {k["type"]: k for k in kids}
    valid = (
        len(kids) == 2
        and set(pair) == {"limit", "stop"}
        and all(k["side"] == "sell" for k in kids)
        and D(pair["limit"]["limit_price"]) == D(b["target"])
        and D(pair["stop"]["stop_price"]) == D(b["stop"])
        and pair["stop"].get("limit_price") is None
    )
    fields = (
        "id",
        "asset_id",
        "symbol",
        "side",
        "qty",
        "filled_qty",
        "type",
        "status",
        "time_in_force",
        "extended_hours",
        "limit_price",
        "stop_price",
        "client_order_id",
        "order_class",
    )
    by_id = {k["id"]: k for k in independent}
    linked = (
        valid
        and len(ids) == 3
        and len(independent) == len(by_id) == 2
        and all(
            k["id"] in by_id
            and all(k.get(f) == by_id[k["id"]].get(f) for f in fields)
            and all(
                not r.get("replaced_by")
                and not r.get("replaces")
                and r.get("parent_order_id", parent["id"]) == parent["id"]
                and not r.get("legs")
                for r in (k, by_id[k["id"]])
            )
            for k in kids
        )
    )
    contingent = bool(
        linked
        and pair["limit"]["status"] == "new"
        and pair["stop"]["status"] == "held"
        and pair["limit"]["id"] in working
        and working.keys() <= {k["id"] for k in kids}
    )
    if owned:
        state = (
            "PROTECTED"
            if (
                owned == buy == 1
                and parent["status"] == "filled"
                and valid
                and linked
                and (
                    contingent
                    or (
                        set(working) == {k["id"] for k in kids}
                        and all(k["status"] == "new" for k in kids)
                    )
                )
                and all(D(k["filled_qty"]) == 0 for k in kids)
            )
            else "UNPROTECTED"
        )
    elif not working and all(r["status"] in terminal for r in rows):
        state = "FLAT" if buy else "NO_FILL"
    elif (
        not buy
        and valid
        and parent["status"] in {"new", "accepted", "accepted_for_bidding", "pending_new"}
        and parent["id"] in working
        and all(k["status"] == "held" for k in kids)
    ):
        state = "UNFILLED"
    else:
        state = "PENDING"
    return dict(
        state=state,
        protectionBasis=("NATIVE_CONTINGENT_STOP" if contingent else "OPEN_PAIR")
        if state == "PROTECTED"
        else None,
        checkedChildren=sorted(by_id),
        parent=parent["id"],
        brokerStatus=parent["status"],
        bought=str(buy),
        owned=str(owned),
        legs=[(k["id"], k["type"], k["status"]) for k in kids],
        executions=fills,
        bookedCash=book["bookedCash"],
        gross=str(flow) if state == "FLAT" else None,
        cashTied=D(book["bookedCash"]) == D(b["cash"]) + flow,
        confirmedNet=None,
    )


async def cycle():
    enabled()
    async with engine.connect() as cx:
        f = async_sessionmaker(cx)
        try:
            async with f.begin() as db:
                await verify(db)
                row = (
                    await db.execute(
                        text("""select ref,body from spy_smoke_approval where native=:n
                  and issuer='alt_paper_control'"""),
                        dict(n=s.MOMENTUM_VALIDATION_ACCOUNT_ID),
                    )
                ).one_or_none()
            if not row:
                return False
            ref, b = row
            cid = "spy-" + ref[:40]
            if (
                digest(b) != ref
                or b["image"] != s.PAPER_EXECUTOR_IMAGE
                or b["native"] != s.MOMENTUM_VALIDATION_ACCOUNT_ID
            ):
                raise ValueError("SMOKE_BINDING_CHANGED")
            await fence(cx, b["scope"], b["native"], b["asset"], session=True)
            async with f.begin() as db:
                entry = await db.scalar(
                    text("select body from spy_smoke_events where ref=:r and event='ENTRY'"),
                    dict(r=ref),
                )
                if entry is None:
                    if now() >= p.stamp(b["expires"]):
                        if b["profile"] == BOUNDED:
                            await notice(
                                db, ref, b, "EXPIRED", "Single-use SPY entry window expired unused."
                            )
                        return True
                    if b["profile"] == BOUNDED:
                        if not window(b, now()):
                            return False
                        exact, deadline = await resolve(db, b)
                        b = b | exact
                    else:
                        deadline = await check(db, b)
                        exact = {}
                    at = await event(
                        db, ref, "ENTRY", dict(client=cid, outcome="UNKNOWN", terms=exact)
                    )
                    send = at is not None
                else:
                    send = False
                    if b["profile"] == BOUNDED:
                        if entry["client"] != cid:
                            raise ValueError("ENTRY_BINDING_CHANGED")
                        b = b | {
                            k: entry["terms"][k]
                            for k in ("limit", "stop", "target", "cash", "quoteAt")
                        }
            if send:
                await request(
                    "POST",
                    "",
                    deadline=deadline,
                    json=dict(
                        symbol="SPY",
                        qty="1",
                        side="buy",
                        type="limit",
                        limit_price=b["limit"],
                        order_class="bracket",
                        time_in_force="gtc",
                        extended_hours=False,
                        client_order_id=cid,
                        take_profit=dict(limit_price=b["target"]),
                        stop_loss=dict(stop_price=b["stop"]),
                    ),
                )
            reader = ReceiptReader()
            try:
                p.check_identity(await reader("/account"), b["native"])
                parent = await reader.parent(cid)
                book = await account_sample(b["native"])
                obs = observation(b, cid, parent, book, await child_reads(reader, parent))
                async with f.begin() as db:
                    await event(db, ref, "READ:" + digest(obs), obs)
                    if obs.get("parent"):
                        await notice(
                            db,
                            ref,
                            b,
                            "IDENTIFIED",
                            "Alpaca Paper identified the SPY parent order.",
                        )
                    if D(obs.get("bought", "0")) > 0:
                        await notice(
                            db,
                            ref,
                            b,
                            "FILL",
                            "SPY entry execution corroborated by broker activity.",
                        )
                    if obs["state"] == "PROTECTED":
                        await notice(
                            db,
                            ref,
                            b,
                            "PROTECTED",
                            "Broker-held SPY stop and target verified for one share.",
                        )
                    if obs["state"] in {"FLAT", "NO_FILL"} and obs.get("cashTied"):
                        await notice(
                            db,
                            ref,
                            b,
                            obs["state"],
                            "SPY terminal state and cash reconciled: " + obs["state"],
                        )
                if obs["state"] == "UNKNOWN":
                    raise ValueError("SPY_SUBMISSION_OUTCOME_UNKNOWN")
                if obs["state"] == "UNPROTECTED":
                    raise ValueError("UNPROTECTED_SPY_POSITION")
                if obs["state"] == "UNFILLED" and now() >= p.stamp(
                    parent["submitted_at"]
                ) + timedelta(seconds=120):
                    fresh = await reader.parent(cid)
                    if fresh != parent:
                        return False
                    async with f.begin() as db:
                        won = await event(
                            db, ref, "CANCEL", dict(parent=parent["id"], outcome="UNKNOWN")
                        )
                    if won:
                        await request("DELETE", "/" + str(UUID(parent["id"])))
                return obs["state"] in {"FLAT", "NO_FILL"} and obs["cashTied"]
            finally:
                await reader.close()
        finally:
            await cx.invalidate()


async def incident(reason):
    async with sessions.begin() as db:
        row = (
            await db.execute(
                text("select ref,body from spy_smoke_approval where native=:n"),
                dict(n=s.MOMENTUM_VALIDATION_ACCOUNT_ID),
            )
        ).one_or_none()
        if not row:
            return
        ref, b = row
        if not await db.scalar(
            text("select 1 from spy_smoke_events where ref=:r and event='ENTRY'"), dict(r=ref)
        ):
            return
        await event(db, ref, "INCIDENT:" + digest(reason), dict(reason=reason))
        await event(db, ref, "HALT", dict(policy="HALT_AND_ALERT"))
        await db.execute(
            insert(Alert)
            .values(
                id=digest([ref, "SPY_HALTED"]),
                scope=b["scope"],
                account_id=b["desk"],
                alert_type="SPY_SMOKE_HALTED",
                severity="CRITICAL",
                message="SPY Paper protection or execution unresolved. Halt entries; separate owner remediation required.",  # noqa: E501
            )
            .on_conflict_do_nothing()
        )


async def run():
    while True:
        try:
            if await cycle():
                return
        except Exception as exc:
            reason = (
                str(exc)
                if isinstance(exc, ValueError) and str(exc).isupper() and len(str(exc)) < 64
                else type(exc).__name__
            )
            await incident(reason)
        await asyncio.sleep(1.5)
