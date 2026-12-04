"""Bounded Paper-only exit step. The successor is the only command target."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.brokers import alpaca_paper as p
from app.brokers import momentum_updates as ws
from app.brokers.mechanical_reader import ReceiptReader
from app.config import settings
from app.database import engine
from app.research.decisions import digest
from app.services import mechanical_gateway as g
from app.services.mechanical_fence import fence
from app.services.standing_grant import pinned
from app.services.standing_probe import ioc_price
from app.services.standing_worker_identity import verify
from app.services.validation_exit_recovery import action, exact, ref
from app.services.validation_timed_exit import next_action


def decide(original, successor, data, receipt, proposal, broker_clock, quote, at):
    if not data or digest(proposal) != successor or proposal["original"] != original:
        return None
    entries = [r for r in data["rows"] if r["kind"] == "ENTRY"]
    if len(entries) != 1:
        return None
    grant = entries[0]["terms"]
    if (
        grant.get("originalExitAuthority") != "KEEP_ORIGINAL_EXIT_TERMS"
        or grant["original"] != original
        or grant["successor"] != successor
        or not receipt.get("cashReconciled")
        or set(receipt["blockers"])
        - {"ORIGINAL_IDENTIFIED", "PARENT_OBSERVED", "EXECUTION_OBSERVED", "PROTECTION_GAP"}
    ):
        return None
    old, lot = (receipt["lots"][k] for k in (original, successor))
    if D(old["owned"]) != D(old["covered"]) or D(lot["owned"]) != 1:
        return None
    order = proposal["order"]
    start, end = exact(order)
    if not start <= at < end or not at - timedelta(seconds=5) <= data["snap"]["start"] <= at:
        return None
    parent = data["parents"][successor]
    claims = data["history"][successor]
    if (
        not parent
        or set(claims) - {"CANCEL_PAIR"}
        or parent["client_order_id"] != grant["successorClient"]
    ):
        return None
    legs = {r["type"]: r for r in parent.get("legs") or []}
    if len(parent.get("legs") or []) != 2 or set(legs) != {"limit", "stop"}:
        return None
    ids = [legs[k]["id"] for k in ("limit", "stop")]
    if any(receipt["orders"].get(oid) != [successor, k] for oid, k in zip(ids, ("limit", "stop"))):
        return None
    open_ids = set(data["snap"]["openOrderIds"]) & set(ids)
    prior = {}
    if claims:
        if claims["CANCEL_PAIR"] != action(successor, "CANCEL_PAIR", ids):
            return None
        prior["cancel"] = ids
    state = dict(
        owned=lot["owned"], state="PROTECTED" if D(lot["covered"]) == 1 else "EXIT_PENDING"
    )
    step = next_action(order, parent, state, open_ids, prior, broker_clock, quote, at)
    if step == "CANCEL_PAIR":
        return action(successor, step, ids)
    if step == "CLOSE":
        return action(successor, "IOC", ids) | dict(floor=ioc_price(quote["bp"], order["tick"]))
    return None


async def tick(original, successor):
    from app.validation_worker import enabled, request

    enabled()
    return await _tick(
        original,
        successor,
        engine,
        ReceiptReader,
        p.read,
        request,
        lambda: datetime.now(UTC),
        verify,
        pinned,
        ws.updates,
    )


async def _tick(
    original, successor, db_engine, reader, market, send, clock, verify_role, check_gate, stream
):
    # A committed but ambiguous IOC is lookup-only across every restart. A
    # confirmed sibling cancellation can advance to a distinct IOC, never
    # another cancel. Do not touch foreign legs or manufacture a fill.
    async with db_engine.connect() as cx:
        sessions = async_sessionmaker(cx, expire_on_commit=False)
        try:
            async with sessions.begin() as db:
                await verify_role(db)
                ctx = await g.checks.context(db, original, "PREFLIGHT")
                if (
                    ctx["successor"] != successor
                    or ctx["native"] != settings.MOMENTUM_VALIDATION_ACCOUNT_ID
                ):
                    raise ValueError("SUCCESSOR_BINDING_CHANGED")
            await fence(cx, ctx["scope"], ctx["native"], ctx["asset"], session=True)
            data = {}
            result = await g._recover(original, successor, sessions, reader, clock, inspect=data)
            if not data or not data["rows"]:
                return result
            gen = stream.generation
            async with sessions.begin() as db:
                await check_gate(db, ctx["scope"], ctx["desk"], ctx["native"])
                proposal = await db.scalar(
                    text("select proposal from mechanical_pairs_v2 where successor=:s"),
                    dict(s=successor),
                )
                if data["rows"][0]["terms"].get("release") != settings.PAPER_EXECUTOR_IMAGE:
                    return result
                if not stream.connected or stream.native != ctx["native"]:
                    return result
                parent = data["parents"].get(successor)
                if (
                    parent
                    and clock() >= p.stamp(proposal["order"]["cancelAt"])
                    and parent.get("client_order_id") == ctx["successorClient"]
                    and parent.get("status") == "new"
                    and D(parent["filled_qty"]) == 0
                    and set(result["receipt"]["blockers"])
                    <= {"PARENT_OBSERVED", "ORIGINAL_IDENTIFIED", "EXECUTION_OBSERVED"}
                    and result["receipt"].get("cashReconciled")
                    and not data["history"][successor]
                    and parent["id"] in data["snap"]["openOrderIds"]
                    and len(parent.get("legs") or []) == 2
                    and all(
                        k["status"] == "held" and D(k["filled_qty"]) == 0 for k in parent["legs"]
                    )
                    and any(r["kind"] == "ENTRY" for r in data["rows"])
                    and not any(r["kind"] == "CANCEL_PARENT" for r in data["rows"])
                ):
                    oid = str(UUID(parent["id"]))
                    cmd = dict(
                        kind="CANCEL_PARENT",
                        ticket=successor,
                        parent=oid,
                        client="vx-" + ref(successor, "CANCEL_PARENT")[:40],
                    )
                    won = await db.scalar(
                        text("""insert into mechanical_claims_v2(successor,kind,client,command,preflight)  # noqa: E501
                        values(:s,'CANCEL_PARENT',:c,cast(:cmd as jsonb),:p) on conflict do nothing returning successor"""),  # noqa: E501
                        dict(
                            s=successor,
                            c=cmd["client"],
                            cmd=json.dumps(cmd),
                            p=data["rows"][0]["preflight"],
                        ),
                    )
                    # Persist the claim before transport. The successful path
                    # remains serialized by the physical connection's locks.
                    await db.commit()
                    if won:
                        latest = await market("/orders/" + oid, dict(nested="true"))
                        deadline = data["snap"]["start"] + timedelta(seconds=5)
                        if (
                            latest == parent
                            and clock() < deadline
                            and stream.connected
                            and stream.native == ctx["native"]
                            and stream.generation == gen
                        ):
                            await send("DELETE", "/" + oid, deadline=deadline)
                    return result
                if not exact(proposal["order"])[0] <= clock() < exact(proposal["order"])[1]:
                    return result
                clk = await market("/clock")
                q = await market("/stocks/AAPL/quotes/latest", dict(feed="iex"), market=True)
                if q.get("symbol") != "AAPL":
                    return result
                cmd = decide(
                    original, successor, data, result["receipt"], proposal, clk, q["quote"], clock()
                )
                if not cmd:
                    return result
                # For an IOC, positively verify *both* canceled children using
                # their native endpoints too. No open-list absence inference.
                if cmd["kind"] == "IOC":
                    for leg in data["parents"][successor]["legs"]:
                        r = await market("/orders/" + str(UUID(leg["id"])))
                        if (
                            any(
                                r.get(k) != leg.get(k)
                                for k in (
                                    "id",
                                    "asset_id",
                                    "symbol",
                                    "side",
                                    "qty",
                                    "status",
                                    "filled_qty",
                                    "type",
                                    "client_order_id",
                                )
                            )
                            or r["status"] not in {"canceled", "expired"}
                            or D(r["filled_qty"]) != 0
                        ):
                            return result
                pre = data["rows"][0]["preflight"]
                won = await db.scalar(
                    text("""insert into mechanical_claims_v2(successor,kind,client,command,preflight)  # noqa: E501
                    values(:s,:k,:c,cast(:cmd as jsonb),:p) on conflict do nothing returning successor"""),  # noqa: E501
                    dict(s=successor, k=cmd["kind"], c=cmd["client"], cmd=json.dumps(cmd), p=pre),
                )
            if not won:
                return result
            deadline = min(
                exact(proposal["order"])[1],
                data["snap"]["start"] + timedelta(seconds=5),
                p.stamp(clk["timestamp"]) + timedelta(seconds=5),
                p.stamp(q["quote"]["t"]) + timedelta(seconds=10),
            )
            if (
                clock() >= deadline
                or not stream.connected
                or stream.native != ctx["native"]
                or stream.generation != gen
            ):
                return result
            async with asyncio.timeout(3):
                if cmd["kind"] == "CANCEL_PAIR":
                    await send("DELETE", "/" + str(UUID(cmd["legs"][0])), deadline=deadline)
                else:
                    await send(
                        "POST",
                        "",
                        deadline=deadline,
                        json=dict(
                            symbol="AAPL",
                            side="sell",
                            type="limit",
                            time_in_force="ioc",
                            qty="1",
                            extended_hours=False,
                            limit_price=cmd["floor"],
                            client_order_id=cmd["client"],
                        ),
                    )
            return result
        finally:
            await cx.invalidate()
