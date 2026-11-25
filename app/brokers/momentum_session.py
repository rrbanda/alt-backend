"""Bounded ALT-MOM-01 observations and one committed Paper write."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID

import httpx

from app.brokers import alpaca_paper as p
from app.config import settings
from app.research import entry_timing as timing
from app.services import bracket_certification as cert
from app.services.momentum_lifecycle import whole


def verify_profile(plan, *, lookup=False):
    if plan.get("groupMode") == cert.VALIDATION:
        from app.services.one_shot_validation import plan_bound
        from app.services.standing_swing import worker_binding

        worker_binding(plan["account"])
        a = plan["ownerTerms"]
        if (
            not settings.PAPER_RANKED_PILOT_WORKER
            or a["image"] != settings.PAPER_EXECUTOR_IMAGE
            or plan["scope"] != settings.gate_scope
        ):
            raise ValueError("VALIDATION_DEPLOYMENT_CHANGED")
        plan_bound(plan, a, plan["validationConsent"])
        return
    if plan.get("groupMode") == cert.STANDING:
        from app.services.standing_swing import worker_binding

        worker_binding(plan["account"])
        proof = plan.get("mechanicalReceipt")
        if plan.get("automation"):
            from app.research.decisions import digest
            from app.services import auto_ranked_pilot as pilot

            proof = plan.get("spyTerminalReceipt")
            if (
                not settings.PAPER_RANKED_PILOT_WORKER
                or plan["automation"] != pilot.VERSION
                or plan.get("mechanicalReceipt") is not None
                or not re.fullmatch(r"[a-f0-9]{64}", proof or "")
                or ("legacyCommissioning" in plan and proof != digest(plan["legacyCommissioning"]))
            ):
                raise ValueError("PILOT_ADAPTER_PROOF_REQUIRED")
            pilot.check_plan(plan, pilot.CAPS)
        if not plan.get("standingGrant") or not proof or plan["scope"] != settings.gate_scope:
            raise ValueError("STANDING_RANKED_AUTHORITY_REQUIRED")
        return
    raise ValueError("STANDING_RANKED_AUTHORITY_REQUIRED")


async def sample(plan, claims, now):
    verify_profile(plan, lookup=bool(claims))
    acct = await p.read("/account")
    p.check_identity(acct, plan["account"])
    clock = await p.read("/clock")
    positions = await p.read("/positions", shape=list)
    orders = await p.read(
        "/orders", dict(status="open", limit=500, nested="false" if claims else "true"), shape=list
    )
    if len(orders) >= 500:
        raise ValueError("MOM_OPEN_ORDER_COVERAGE_UNKNOWN")
    owned = [r for r in positions if r["asset_id"] == plan["asset"]]
    if len(owned) > 1 or any(r["side"] != "long" for r in owned):
        raise ValueError("MOM_POSITION_CONFLICT")
    observed = {}
    direct_children = {}
    for c in claims.values():
        if c["kind"] in {"ENTRY", "OCO", "CLOSE"}:
            row = await p.read("/orders:by_client_order_id", dict(client_order_id=c["id"]))
            if c["kind"] == "OCO" or (c["kind"] == "ENTRY" and plan["groupMode"] in cert.BRACKETS):
                native = str(UUID(row["id"]))
                row = await p.read("/orders/" + native, dict(nested="true"))
                if row.get("id") != native:
                    raise ValueError("MOM_ORDER_ID_CONFLICT")
            if row["client_order_id"] != c["id"]:
                raise ValueError("MOM_ORDER_ID_CONFLICT")
            if (
                (plan.get("automation") or plan.get("groupMode") == cert.VALIDATION)
                and c["kind"] == "ENTRY"
                and row["status"] == "filled"
            ):
                for child in row.get("legs") or []:
                    oid = str(UUID(child["id"]))
                    if oid in direct_children or len(direct_children) >= 2:
                        raise ValueError("MOM_CHILD_ID_CONFLICT")
                    direct_children[oid] = await p.read("/orders/" + oid)
            observed[c["id"]] = row
    fills = (
        await p.read(
            "/account/activities/FILL",
            dict(after=plan["entryAt"].isoformat(), direction="desc", page_size=100),
            shape=list,
        )
        if claims
        else []
    )
    if len(fills) >= 100:
        raise ValueError("MOM_ACTIVITY_COVERAGE_INCOMPLETE")
    book = dict(
        owned=whole(owned[0]["qty"]) if owned else 0,
        workingIds=[r["id"] for r in orders if r["asset_id"] == plan["asset"]],
        orders=observed,
        directChildren=direct_children,
        openRows=orders,
        activities=fills,
        sessionClose=p.stamp(clock["next_close"]),
        clockAt=p.stamp(clock["timestamp"]),
        isOpen=clock["is_open"] is True,
        earningsDue=False,
    )
    if not claims:
        from app.services.paper_balance import capacity

        if "openingOrderDigest" in plan:
            from app.research.decisions import digest
            from app.services.momentum_morning import order_identity

            if digest(order_identity(orders)) != plan["openingOrderDigest"]:
                raise ValueError("MOM_PROTECTIVE_ORDER_CHANGED")

        if (
            D(p.amount(acct["equity"])) != D(plan["openingEquity"])
            or sorted(x["asset_id"] for x in positions) != plan["occupiedAssets"]
            or (
                "openingPositionRiskValues" in plan
                and {x["asset_id"]: D(x["market_value"]) for x in positions}
                != {k: D(v) for k, v in plan["openingPositionRiskValues"].items()}
            )
        ):
            raise ValueError("MOM_OPENING_PORTFOLIO_CHANGED")

        if sorted(o["id"] for o in orders) != plan.get("openingOrderIds", []) or capacity(
            acct, plan["cashReserveUsd"]
        ) < plan["units"] * D(plan["limit"]) + D(plan["feeBoundUsd"]) + D(plan["otherReservedUsd"]):
            raise ValueError("MOM_CAPACITY_CHANGED")
        asset = await p.read("/assets/" + str(UUID(plan["asset"])))
        if (
            asset["id"] != plan["asset"]
            or asset["class"] != "us_equity"
            or asset["symbol"] != plan["symbol"]
            or asset["status"] != "active"
            or asset["tradable"] is not True
        ):
            raise ValueError("ASSET_CHANGED")
        q = await p.read(
            "/stocks/" + plan["symbol"] + "/quotes/latest",
            dict(feed=plan["quoteFeed"]),
            market=True,
        )
        v = q["quote"]
        at = p.stamp(v["t"])
        timing.check_open(plan, datetime.now(UTC), book["clockAt"], at)
        if (
            q["symbol"] != plan["symbol"]
            or v.get("c") != ["R"]
            or (plan["quoteFeed"] == "iex" and (v.get("bx") != "V" or v.get("ax") != "V"))
            or min(D(p.amount(v[x])) for x in ("bs", "as")) <= 0
            or at > datetime.now(UTC)
        ):
            raise ValueError("MOM_QUOTE_UNVERIFIED")
        book.update(
            bid=D(p.amount(v["bp"])),
            ask=D(p.amount(v["ap"])),
            quoteUntil=at + timedelta(seconds=10),
        )
    return book


async def send(plan, cmd, prewrite):
    verify_profile(plan)
    await p.identity(plan["account"])
    kind = cmd["kind"]
    if plan["groupMode"] == cert.VALIDATION and kind not in ("ENTRY", "CANCEL_PARENT"):
        raise ValueError("VALIDATION_NATIVE_EXIT_ONLY")
    if kind in {"CANCEL_PARENT", "CANCEL_GROUP"}:
        method, path, kw = "DELETE", "/v2/orders/" + str(UUID(cmd["key"])), {}
    else:
        wire = dict(
            symbol=plan["symbol"],
            qty=str(cmd["qty"]),
            client_order_id=cmd["id"],
            extended_hours=False,
        )
        if kind == "ENTRY":
            wire.update(side="buy", type="limit", time_in_force="day", limit_price=plan["limit"])
            if plan["groupMode"] in cert.BRACKETS:
                wire.update(
                    time_in_force="gtc",
                    order_class="bracket",
                    take_profit=dict(limit_price=plan["target"]),
                    stop_loss=dict(stop_price=plan["stop"]),
                )
        elif kind == "CLOSE":
            wire.update(side="sell", type="market", time_in_force="day")
        elif kind == "OCO":
            wire.update(
                side="sell",
                type="limit",
                time_in_force="gtc",
                order_class="oco",
                take_profit=dict(limit_price=plan["target"]),
                stop_loss=dict(stop_price=plan["stop"]),
            )
        else:
            raise ValueError("MOM_UNKNOWN_WRITE")
        method, path, kw = "POST", "/v2/orders", dict(json=wire)
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=settings.ALPACA_READ_TIMEOUT_SECONDS
    ) as client:
        await prewrite()
        if plan["groupMode"] == cert.VALIDATION:
            from sqlalchemy import text

            from app.database import async_session_factory
            from app.research.decisions import digest
            from app.services.one_shot_validation import authorized, plan_bound

            async with async_session_factory() as db:
                a = await authorized(
                    db,
                    plan["id"],
                    plan["desk"],
                    plan["account"],
                    entry=kind == "ENTRY",
                    now=datetime.now(UTC),
                )
                plan_bound(plan, a, plan["id"])
                row = (
                    await db.execute(
                        text("""select w.command,t.client from momentum_writes w
                    join validation_once_attempts t on t.ref=w.position_id
                    where w.id=:w and w.position_id=:r"""),
                        dict(w=cmd["id"], r=plan["id"]),
                    )
                ).one_or_none()
                expected = (
                    "mom-"
                    + digest([plan["scope"], plan["account"], plan["id"], "ENTRY", "entry"])[:40]
                )
                if not row or row.command != cmd or row.client != expected:
                    raise ValueError("VALIDATION_COMMITTED_COMMAND_REQUIRED")
        from app.services.incident_journal import handoff

        with handoff():
            if (
                kind == "ENTRY"
                and (timing.fields(plan) or plan["groupMode"] == cert.VALIDATION)
                and not datetime.now(UTC) < plan["entryDeadline"]
            ):
                raise ValueError("OPEN_HANDOFF_EXPIRED")
            response = await client.request(
                method,
                p.PAPER + path,
                **kw,
                headers={
                    "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
                    "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
                },
            )
            response.raise_for_status()
