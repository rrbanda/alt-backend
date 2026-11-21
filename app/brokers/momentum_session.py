"""Bounded ALT-MOM-01 observations and one committed Paper write."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID

import httpx

from app.brokers import alpaca_paper as p
from app.brokers import postfill
from app.config import settings
from app.services import bracket_certification as cert
from app.services.momentum_lifecycle import whole


def verify_profile(plan, *, lookup=False):
    if plan.get("groupMode") == cert.STANDING:
        from app.services.standing_swing import worker_binding

        worker_binding(plan["account"])
        if (
            not plan.get("standingGrant")
            or not plan.get("mechanicalReceipt")
            or plan["scope"] != settings.gate_scope
        ):
            raise ValueError("STANDING_RANKED_AUTHORITY_REQUIRED")
        return
    if plan.get("groupMode") == cert.EXECUTION:
        from app.momentum_worker import RELEASES

        if (
            settings.TRADING_MODE != "PAPER"
            or settings.ENVIRONMENT not in {"test", "paper"}
            or settings.INSTALLATION_ID.startswith("momentum-native-")
            or settings.MOMENTUM_NATIVE_ACCOUNT_ID
            or plan["scope"] != settings.gate_scope
            or not plan.get("authorizationId")
            or (
                not lookup
                and (
                    not plan.get("riskCertification")
                    or plan["riskCertification"]
                    != cert.reference(
                        plan["scope"], plan["desk"], plan["account"], datetime.now(UTC)
                    )
                    or not plan.get("release")
                    or plan["release"]
                    != RELEASES.get((plan["scope"], plan["account"], cert.EXECUTION))
                )
            )
        ):
            raise ValueError("EXISTING_RANKED_AUTHORITY_REQUIRED")
        return
    if plan.get("groupMode") not in {"NATIVE_BRACKET_V1", "PER_FILL", "AGGREGATE"}:
        # In particular, a preparation-only profile must never become a simple buy.
        raise ValueError("UNRELEASED_MOMENTUM_PROCEDURE")
    dedicated = settings.INSTALLATION_ID.startswith("momentum-native-")
    bracket = plan.get("groupMode") == "NATIVE_BRACKET_V1"
    if dedicated or bracket or settings.MOMENTUM_NATIVE_ACCOUNT_ID:
        from app.services.native_equity import binding

        if (
            not dedicated
            or not bracket
            or plan["account"] != binding()
            or plan["scope"] != settings.gate_scope
            or not plan.get("authorizationId")
        ):
            raise ValueError("DEDICATED_RANKED_AUTHORITY_REQUIRED")


async def sample(plan, claims, now):
    verify_profile(plan, lookup=bool(claims))
    if plan.get("groupMode") != cert.STANDING:
        postfill.enabled()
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
    if plan.get("groupMode") != cert.STANDING:
        postfill.enabled()
    await p.identity(plan["account"])
    kind = cmd["kind"]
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
