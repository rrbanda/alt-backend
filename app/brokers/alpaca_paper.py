"""AR-002/003: read-only Alpaca transport. Only the two SDK origins are reachable."""

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from uuid import UUID

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from app.config import settings

PAPER = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"


def fail(code="ALPACA_OBSERVATION_INVALID", status=503):
    raise HTTPException(status, {"error": code})


def configured():
    if (
        settings.ENVIRONMENT != "paper"
        or settings.TRADING_MODE != "PAPER"
        or settings.ALPACA_BASE_URL.rstrip("/") not in {PAPER, PAPER + "/v2"}
        or not all(
            (
                settings.ALPACA_EXPECTED_ACCOUNT_NUMBER,
                settings.ALPACA_KEY_ID,
                settings.ALPACA_SECRET_KEY,
            )
        )
    ):
        fail("ALPACA_PAPER_NOT_CONFIGURED")


def amount(value, *, signed=False):
    try:
        d = Decimal(str(value))
        if (
            not d.is_finite()
            or (not signed and d < 0)
            or d.adjusted() >= 20
            or d.as_tuple().exponent < -18
        ):
            fail()
        return format(d, "f")
    except (InvalidOperation, TypeError, ValueError):
        fail()


def stamp(value):
    try:
        d = datetime.fromisoformat(value)
        if d.tzinfo is None:
            fail()
        return d.astimezone(UTC)
    except (ValueError, TypeError):
        fail()


def _fetch(path, params, origin, version):
    from alpaca.common.exceptions import APIError
    from alpaca.common.rest import RESTClient
    from requests import RequestException

    client = RESTClient(
        api_key=settings.ALPACA_KEY_ID,
        secret_key=settings.ALPACA_SECRET_KEY,
        base_url=origin,
        api_version=version,
    )
    client._session.trust_env = False
    client._retry = 0
    client._session.request = partial(client._session.request, timeout=(
        settings.ALPACA_CONNECT_TIMEOUT_SECONDS, settings.ALPACA_READ_TIMEOUT_SECONDS))

    def decode_exact(response, **_):
        response.json = partial(response.json, parse_float=Decimal)
        return response

    client._session.hooks["response"].append(decode_exact)
    try:
        return client.get(path, params)
    except APIError as exc:
        fail(
            {
                403: "ALPACA_PERMISSION_DENIED",
                401: "ALPACA_AUTH_FAILED",
                429: "ALPACA_RATE_LIMITED",
                404: "ALPACA_RESOURCE_UNAVAILABLE",
            }.get(exc.status_code, "ALPACA_UNAVAILABLE")
        )
    except (RequestException, ValueError):
        fail("ALPACA_UNAVAILABLE")
    finally:
        client._session.close()


async def read(path, params=None, *, market=False, version="v2", shape=dict):
    configured()
    result = await run_in_threadpool(_fetch, path, params or {}, DATA if market else PAPER, version)
    if not isinstance(result, shape):
        fail()
    return result


async def identity(bound=None):
    account = await read("/account")
    return check_identity(account, bound)


def check_identity(account, bound):
    if account.get("account_number") != settings.ALPACA_EXPECTED_ACCOUNT_NUMBER:
        fail("ALPACA_ACCOUNT_MISMATCH")
    try:
        ref = str(UUID(account["id"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        fail()
    if bound and ref != bound:
        fail("ALPACA_BINDING_CHANGED")
    return ref


async def verify_account(account):
    assert_binding(account)
    await identity(account.broker_account_ref)


def assert_binding(account):
    if (
        account.method != "BROKER_READ"
        or account.provider != "ALPACA"
        or account.disconnected_at
        or not account.broker_account_ref
    ):
        fail("ACTIVE_ALPACA_BINDING_REQUIRED")


async def positions(account):
    await verify_account(account)
    result = await read("/positions", shape=list)
    now = datetime.now(UTC)
    items = []
    for row in result:
        if not isinstance(row, dict) or not isinstance(row.get("asset_id"), str):
            fail()
        if row.get("side") != "long":
            fail("UNSUPPORTED_POSITION_SIDE")
        items.append(
            dict(
                positionId=f"{account.id}:{row['asset_id']}",
                ticketId=None,
                instrumentId=row["asset_id"],
                ownedUnits=amount(row.get("qty")),
                protectedUnits=None,
                protectionStatus="UNCONFIRMED",
                ownership="UNKNOWN",
                observedAt=now,
                exitSession=None,
                unrealizedPnlUsd=None
                if row.get("unrealized_pl") is None
                else amount(row["unrealized_pl"], signed=True),
            )
        )
    return dict(
        accountId=account.id,
        mode="PAPER",
        observedAt=now,
        coverage="PARTIAL" if items else "COMPLETE",
        nextCursor=None,
        items=items,
    )


async def history(account):
    await verify_account(account)
    data = await read("/account/portfolio/history", {"period": settings.ALPACA_HISTORY_PERIOD, "timeframe": "1D"})
    times, values = data.get("timestamp"), data.get("equity")
    if not isinstance(times, list) or not isinstance(values, list) or len(times) != len(values):
        fail()
    try:
        items = [
            dict(
                observedAt=datetime.fromtimestamp(t, UTC),
                equityUsd=None if v is None else amount(v),
                externalFlowUsd=None,
                mode="PAPER",
                coverage="PARTIAL",
            )
            for t, v in zip(times, values, strict=True)
        ]
    except (ValueError, OverflowError, OSError, TypeError):
        fail()
    return dict(items=items, nextCursor=None)


async def instrument(identifier):
    configured()
    if (
        not identifier
        or not re.fullmatch(r"[a-zA-Z0-9.-]{1,64}", identifier)
        or identifier in {".", ".."}
    ):
        fail("ALPACA_INSTRUMENT_REQUIRED", 400)
    asset = await read("/assets/" + identifier)
    if (
        asset.get("class") != "us_equity"
        or not isinstance(asset.get("id"), str)
        or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", asset.get("symbol") or "")
        or identifier.upper() not in {asset["id"].upper(), asset["symbol"]}
    ):
        fail("UNSUPPORTED_INSTRUMENT")
    return asset["id"], asset["symbol"]


async def recent_orders():
    data = await read("/orders", {"status": "all", "nested": "true", "limit": settings.ALPACA_ORDER_LIMIT}, shape=list)
    result = {}
    for parent in data:
        if not isinstance(parent, dict):
            fail()
        for row in [parent, *(parent.get("legs") or [])]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                fail()
            result[row["id"]] = row
    return result


async def matched_order(account,leg_id,broker_ref):
    """Recover a lost acknowledgment by its precommitted client ID, even off the recent page."""
    await verify_account(account)
    found=await read("/orders:by_client_order_id",{"client_order_id":leg_id})
    native=found.get("id")
    if not isinstance(native,str) or found.get("client_order_id")!=leg_id or (broker_ref and native!=broker_ref):
        fail("ALPACA_ORDER_BINDING_MISMATCH")
    try:
        identifier=UUID(native)
    except ValueError:
        fail()
    nested=await read(f"/orders/{identifier}",{"nested":"true"})
    if nested.get("id")!=native or nested.get("client_order_id")!=leg_id:
        fail("ALPACA_ORDER_BINDING_MISMATCH")
    return nested


async def observations(account, cursor=None):
    """Provider-native orders and executions may have no desk ticket."""
    assert_binding(account)
    data = await read("/account")
    check_identity(data, account.broker_account_ref)
    if data.get("currency") != "USD":
        fail("NON_USD_ACCOUNT")
    orders = await recent_orders()
    fill_params = {"page_size": settings.ALPACA_FILL_PAGE_SIZE, "direction": "desc"}
    if cursor:
        fill_params["page_token"] = cursor
    fills = await read("/account/activities/FILL", fill_params, shape=list)
    try:
        return dict(
            accountId=account.id,
            mode="PAPER",
            observedAt=datetime.now(UTC),
            coverage="PARTIAL",
            source="ALPACA_PAPER",
            equityUsd=amount(data["equity"], signed=True),
            cashUsd=amount(data["cash"], signed=True),
            buyingPowerUsd=amount(data["buying_power"]),
            tradingBlocked=data["trading_blocked"],
            orders=[
                dict(
                    brokerOrderId=o["id"],
                    clientOrderId=o.get("client_order_id"),
                    instrumentId=o["asset_id"],
                    symbol=o["symbol"],
                    side=o["side"],
                    type=o["type"],
                    status=o["status"],
                    requestedUnits=None if o.get("qty") is None else amount(o["qty"]),
                    filledUnits=amount(o["filled_qty"]),
                    updatedAt=stamp(o["updated_at"]),
                )
                for o in orders.values()
            ],
            fills=[
                dict(
                    activityId=f["id"],
                    brokerOrderId=f["order_id"],
                    symbol=f["symbol"],
                    side=f["side"],
                    quantity=amount(f["qty"]),
                    priceUsd=amount(f["price"]),
                    occurredAt=stamp(f["transaction_time"]),
                )
                for f in fills
            ],
            nextFillCursor=fills[-1]["id"] if len(fills) == settings.ALPACA_FILL_PAGE_SIZE else None,
        )
    except (KeyError, TypeError):
        fail()


def _post(path, body, origin=PAPER, version="v2"):
    """Synchronous POST to Alpaca.  Reuses the same session pattern as _fetch."""
    from alpaca.common.exceptions import APIError
    from alpaca.common.rest import RESTClient
    from requests import RequestException

    client = RESTClient(
        api_key=settings.ALPACA_KEY_ID,
        secret_key=settings.ALPACA_SECRET_KEY,
        base_url=origin,
        api_version=version,
    )
    client._session.trust_env = False
    client._retry = 0
    client._session.request = partial(
        client._session.request,
        timeout=(settings.ALPACA_CONNECT_TIMEOUT_SECONDS, settings.ALPACA_READ_TIMEOUT_SECONDS),
    )
    try:
        return client.post(path, body)
    except APIError as exc:
        fail(
            {
                403: "ALPACA_PERMISSION_DENIED",
                401: "ALPACA_AUTH_FAILED",
                422: "ALPACA_ORDER_REJECTED",
                429: "ALPACA_RATE_LIMITED",
            }.get(exc.status_code, "ALPACA_UNAVAILABLE")
        )
    except (RequestException, ValueError):
        fail("ALPACA_UNAVAILABLE")
    finally:
        client._session.close()


async def submit_order(order) -> str:
    """
    AR-002: submit a bracket limit order and return the Alpaca order UUID.

    Uses order_class='bracket' so the entry TIF is DAY and the stop-loss child
    is automatically GTC — resolving the OTO single-TIF constraint.

    Blocked by E04_PAPER_OBSERVATION_REQUIRED until a full paper round-trip
    has been observed and recorded.  Callers must check profile_vetoes() first.

    The Alpaca bracket payload:
        {
          "symbol": "<instrument>",
          "qty": "<whole shares>",
          "side": "buy",
          "type": "limit",
          "time_in_force": "day",           ← entry leg only
          "limit_price": "<bound>",
          "order_class": "bracket",
          "stop_loss": {"stop_price": "<stop>"}  ← child is always GTC
        }

    The client_order_id is set to leg_id so a lost ACK can be recovered via
    matched_order().
    """
    from app.brokers.alpaca_order_terms import ORDER_CLASS, ENTRY_TIF, profile_vetoes

    configured()
    remaining = profile_vetoes()
    if remaining:
        fail("SUBMISSION_VETOED_" + remaining[0], 503)

    body = {
        "symbol": order.instrument_id,
        "qty": str(int(order.quantity)),
        "side": order.side.lower(),
        "type": "limit",
        "time_in_force": ENTRY_TIF.lower(),
        "limit_price": str(order.limit_price),
        "order_class": ORDER_CLASS,
        "stop_loss": {"stop_price": str(order.stop_price)},
        "client_order_id": order.leg_id,
        "extended_hours": False,
    }

    result = await run_in_threadpool(_post, "/orders", body)
    if not isinstance(result, dict) or not isinstance(result.get("id"), str):
        fail("ALPACA_ORDER_RESPONSE_INVALID")
    return str(UUID(result["id"]))


def order_observation(row, item):
    side = "buy" if item.role == "ENTRY" else "sell"
    if (
        row.get("asset_id") != item.instrumentId
        or row.get("client_order_id") != item.legId
        or row.get("side") != side
    ):
        fail("ALPACA_ORDER_BINDING_MISMATCH")
    requested = Decimal(amount(row.get("qty")))
    filled = Decimal(amount(row.get("filled_qty")))
    if requested != Decimal(item.requestedUnits) or filled > requested:
        fail("ALPACA_ORDER_QUANTITY_CONFLICT")
    status = {
        "new": "ACKNOWLEDGED",
        "accepted": "ACKNOWLEDGED",
        "pending_new": "PENDING",
        "filled": "FILLED",
        "partially_filled": "PARTIAL",
        "rejected": "REJECTED",
        "expired": "EXPIRED",
        "canceled": "CANCELLED",
    }.get(row.get("status"), "UNKNOWN")
    if (status == "FILLED" and requested != filled) or (
        status == "PARTIAL" and not 0 < filled < requested
    ):
        fail("ALPACA_ORDER_QUANTITY_CONFLICT")
    return dict(
        status=status,
        filledUnits=format(filled, "f") if status != "UNKNOWN" or filled else None,
        remainingUnits=format(requested - filled, "f") if status != "UNKNOWN" else None,
        observedAt=stamp(row.get("updated_at")),
    )
