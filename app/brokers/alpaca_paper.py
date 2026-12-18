"""AR-002/003: read-only Alpaca transport. Only the two SDK origins are reachable."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, overload
from uuid import UUID

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from app.config import settings

if TYPE_CHECKING:
    from alpaca.common.rest import RESTClient
    from requests import Response

    from app.models.account import Account

PAPER = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"


def fail(code: str = "ALPACA_OBSERVATION_INVALID", status: int = 503) -> NoReturn:
    raise HTTPException(status, {"error": code})


def configured() -> None:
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


def amount(value: object, *, signed: bool = False) -> str:
    try:
        d = Decimal(str(value))
        exponent = d.as_tuple().exponent
        if (
            not d.is_finite()
            or (not signed and d < 0)
            or d.adjusted() >= 20
            or (isinstance(exponent, int) and exponent < -18)
        ):
            fail()
        return format(d, "f")
    except (InvalidOperation, TypeError, ValueError):
        fail()


def stamp(value: Any) -> datetime:
    try:
        d = datetime.fromisoformat(value)
        if d.tzinfo is None:
            fail()
        return d.astimezone(UTC)
    except (ValueError, TypeError):
        fail()


def _client(origin: str, version: str) -> RESTClient:
    from alpaca.common.rest import RESTClient

    client = RESTClient(
        api_key=settings.ALPACA_KEY_ID,
        secret_key=settings.ALPACA_SECRET_KEY,
        base_url=origin,
        api_version=version,
    )
    client._session.trust_env = False
    client._retry = 0
    # per-instance wrap of requests.Session.request (stubs type it as a method)
    client._session.request = partial(  # type: ignore[method-assign]
        client._session.request,
        allow_redirects=False,
        timeout=(settings.ALPACA_CONNECT_TIMEOUT_SECONDS, settings.ALPACA_READ_TIMEOUT_SECONDS),
    )

    def decode_exact(response: Response, **_: Any) -> Response:
        # per-instance wrap of requests.Response.json (stubs type it as a method)
        response.json = partial(response.json, parse_float=Decimal)  # type: ignore[method-assign]
        return response

    client._session.hooks["response"].append(decode_exact)
    return client


def _get(client: RESTClient, path: str, params: dict[str, Any]) -> Any:
    from alpaca.common.exceptions import APIError
    from requests import ConnectionError, RequestException, Timeout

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
    except (ConnectionError, Timeout):
        fail("ALPACA_READ_TRANSPORT_UNAVAILABLE")
    except (RequestException, ValueError):
        fail("ALPACA_UNAVAILABLE")


def _fetch(path: str, params: dict[str, Any], origin: str, version: str) -> Any:
    client = _client(origin, version)
    try:
        return _get(client, path, params)
    finally:
        client._session.close()


_ALPACA_STATUS_MAP = {
    403: "ALPACA_PERMISSION_DENIED",
    401: "ALPACA_AUTH_FAILED",
    429: "ALPACA_RATE_LIMITED",
    404: "ALPACA_RESOURCE_UNAVAILABLE",
}


def _mutate(client: RESTClient, path: str, data: dict[str, Any] | None, method: str) -> Any:
    """POST / PUT / DELETE to Alpaca broker API."""
    from alpaca.common.exceptions import APIError
    from requests import ConnectionError, RequestException, Timeout

    try:
        fn = getattr(client, method)
        result = fn(path, data or {})
        return result
    except APIError as exc:
        fail(_ALPACA_STATUS_MAP.get(exc.status_code, "ALPACA_UNAVAILABLE"))
    except (ConnectionError, Timeout):
        fail("ALPACA_READ_TRANSPORT_UNAVAILABLE")
    except (RequestException, ValueError):
        fail("ALPACA_UNAVAILABLE")


def _mutate_fetch(
    path: str, data: dict[str, Any] | None, method: str, origin: str, version: str
) -> Any:
    client = _client(origin, version)
    try:
        return _mutate(client, path, data, method)
    finally:
        client._session.close()


async def mutate(
    path: str,
    data: dict[str, Any] | None = None,
    *,
    method: str = "post",
    version: str = "v2",
    shape: type[dict[str, Any]] | type[None] = dict,
) -> dict[str, Any] | None:
    """Write to Alpaca broker API (POST/PUT/DELETE). Returns parsed response or None for 204."""
    configured()
    result = await run_in_threadpool(_mutate_fetch, path, data, method, PAPER, version)
    if result is None:
        return None
    if not isinstance(result, shape):
        fail()
    return result


class BookReader:
    """One sequential HTTPS session, restricted to the broker book GETs."""

    def __init__(self) -> None:
        configured()
        self.client = _client(PAPER, "v2")

    @overload
    async def __call__(
        self, path: str, params: dict[str, Any] | None = None, *, shape: type[dict[str, Any]] = ...
    ) -> dict[str, Any]: ...

    @overload
    async def __call__(
        self, path: str, params: dict[str, Any] | None = None, *, shape: type[list[Any]]
    ) -> list[Any]: ...

    async def __call__(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        shape: type[dict[str, Any]] | type[list[Any]] = dict,
    ) -> dict[str, Any] | list[Any]:
        if path not in (
            "/account",
            "/account/configurations",
            "/positions",
            "/orders",
            "/account/activities",
        ):
            raise ValueError("BOOK_GET_REQUIRED")
        result = await run_in_threadpool(_get, self.client, path, params or {})
        if not isinstance(result, shape):
            fail()
        return result

    def close(self) -> None:
        self.client._session.close()


@overload
async def read(
    path: str,
    params: dict[str, Any] | None = None,
    *,
    market: bool = False,
    version: str = "v2",
    shape: type[dict[str, Any]] = ...,
) -> dict[str, Any]: ...


@overload
async def read(
    path: str,
    params: dict[str, Any] | None = None,
    *,
    market: bool = False,
    version: str = "v2",
    shape: type[list[Any]],
) -> list[Any]: ...


async def read(
    path: str,
    params: dict[str, Any] | None = None,
    *,
    market: bool = False,
    version: str = "v2",
    shape: type[dict[str, Any]] | type[list[Any]] = dict,
) -> dict[str, Any] | list[Any]:
    configured()
    result = await run_in_threadpool(_fetch, path, params or {}, DATA if market else PAPER, version)
    if not isinstance(result, shape):
        fail()
    return result


async def identity(bound: str | None = None) -> str:
    account = await read("/account")
    return check_identity(account, bound)


def check_identity(account: dict[str, Any], bound: str | None) -> str:
    if account.get("account_number") != settings.ALPACA_EXPECTED_ACCOUNT_NUMBER:
        fail("ALPACA_ACCOUNT_MISMATCH")
    try:
        ref = str(UUID(account["id"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        fail()
    if bound and ref != bound:
        fail("ALPACA_BINDING_CHANGED")
    return ref


async def verify_account(account: Account) -> None:
    assert_binding(account)
    await identity(account.broker_account_ref)


def assert_binding(account: Account) -> None:
    if (
        account.method != "BROKER_READ"
        or account.provider != "ALPACA"
        or account.disconnected_at
        or not account.broker_account_ref
    ):
        fail("ACTIVE_ALPACA_BINDING_REQUIRED")


async def positions(account: Account) -> dict[str, Any]:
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


_VALID_PERIODS = {"1D", "1W", "1M", "3M", "6M", "1A"}
_VALID_HISTORY_TIMEFRAMES = {"1Min", "5Min", "15Min", "1H", "1D"}


async def history(
    account: Account, *, period: str | None = None, timeframe: str | None = None
) -> dict[str, Any]:
    await verify_account(account)
    resolved_period = period or settings.ALPACA_HISTORY_PERIOD
    resolved_timeframe = timeframe or "1D"
    if resolved_period not in _VALID_PERIODS:
        fail("INVALID_HISTORY_PERIOD", 400)
    if resolved_timeframe not in _VALID_HISTORY_TIMEFRAMES:
        fail("INVALID_HISTORY_TIMEFRAME", 400)
    data = await read(
        "/account/portfolio/history",
        {"period": resolved_period, "timeframe": resolved_timeframe},
    )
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
    return dict(items=items, nextCursor=None, period=resolved_period, timeframe=resolved_timeframe)


_VALID_ACTIVITY_TYPES = {"FILL", "DIV", "CSD", "CSW", "TRANS", "JNLC", "JNLS", "REORG", "SSO"}


async def account_activities(
    account: Account, activity_type: str = "FILL", cursor: str | None = None
) -> dict[str, Any]:
    await verify_account(account)
    if activity_type not in _VALID_ACTIVITY_TYPES:
        fail("INVALID_ACTIVITY_TYPE", 400)
    params: dict[str, Any] = {"page_size": settings.ALPACA_FILL_PAGE_SIZE, "direction": "desc"}
    if cursor:
        params["page_token"] = cursor
    fills = await read(f"/account/activities/{activity_type}", params, shape=list)
    try:
        items = []
        for f in fills:
            txn_time = f.get("transaction_time")
            date_str = f.get("date")
            if txn_time:
                occurred_at = stamp(txn_time).isoformat()
            elif date_str:
                occurred_at = datetime.fromisoformat(date_str).replace(tzinfo=UTC).isoformat()
            else:
                occurred_at = None
            net = f.get("net_amount")
            per_share = f.get("per_share_amount")
            items.append(dict(
                activityId=f["id"],
                activityType=f.get("activity_type", activity_type),
                symbol=f.get("symbol"),
                side=f.get("side"),
                quantity=None if f.get("qty") is None else amount(f["qty"]),
                priceUsd=None if f.get("price") is None else amount(f["price"]),
                netAmountUsd=None if net is None else amount(net, signed=True),
                perShareAmountUsd=None if per_share is None else amount(per_share),
                description=f.get("description"),
                occurredAt=occurred_at,
            ))
    except (KeyError, TypeError):
        fail()
    return dict(
        items=items,
        activityType=activity_type,
        nextCursor=fills[-1]["id"] if len(fills) == settings.ALPACA_FILL_PAGE_SIZE else None,
    )


async def account_config(account: Account) -> dict[str, Any]:
    await verify_account(account)
    data = await read("/account/configurations")
    if not isinstance(data, dict):
        fail()
    return dict(
        dtbpCheck=data.get("dtbp_check"),
        fractionalTrading=data.get("fractional_trading"),
        maxMarginMultiplier=data.get("max_margin_multiplier"),
        noShorting=data.get("no_shorting"),
        pdtCheck=data.get("pdt_check"),
        tradeConfirmEmail=data.get("trade_confirm_email"),
        observedAt=datetime.now(UTC).isoformat(),
    )


async def instrument(identifier: str | None) -> tuple[str, str]:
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


async def recent_orders() -> dict[str, dict[str, Any]]:
    data = await read(
        "/orders",
        {"status": "all", "nested": "true", "limit": settings.ALPACA_ORDER_LIMIT},
        shape=list,
    )
    result: dict[str, dict[str, Any]] = {}
    for parent in data:
        if not isinstance(parent, dict):
            fail()
        for row in [parent, *(parent.get("legs") or [])]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                fail()
            result[row["id"]] = row
    return result


async def matched_order(
    account: Account, leg_id: str, broker_ref: str | None
) -> dict[str, Any]:
    """Recover a lost acknowledgment by its precommitted client ID, even off the recent page."""
    await verify_account(account)
    found = await read("/orders:by_client_order_id", {"client_order_id": leg_id})
    native = found.get("id")
    if (
        not isinstance(native, str)
        or found.get("client_order_id") != leg_id
        or (broker_ref and native != broker_ref)
    ):
        fail("ALPACA_ORDER_BINDING_MISMATCH")
    try:
        identifier = UUID(native)
    except ValueError:
        fail()
    nested = await read(f"/orders/{identifier}", {"nested": "true"})
    if nested.get("id") != native or nested.get("client_order_id") != leg_id:
        fail("ALPACA_ORDER_BINDING_MISMATCH")
    return nested


async def observations(account: Account, cursor: str | None = None) -> dict[str, Any]:
    """Provider-native orders and executions may have no desk ticket."""
    assert_binding(account)
    data = await read("/account")
    check_identity(data, account.broker_account_ref)
    if data.get("currency") != "USD":
        fail("NON_USD_ACCOUNT")
    orders = await recent_orders()
    fill_params: dict[str, Any] = {"page_size": settings.ALPACA_FILL_PAGE_SIZE, "direction": "desc"}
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
            nextFillCursor=fills[-1]["id"]
            if len(fills) == settings.ALPACA_FILL_PAGE_SIZE
            else None,
        )
    except (KeyError, TypeError):
        fail()


_WATCHLIST_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9./]{0,8}$")
_WATCHLIST_NAME_RE = re.compile(r"^[\w\s\-]{1,64}$")


def _fmt_watchlist(wl: dict[str, Any]) -> dict[str, Any]:
    assets = wl.get("assets") or []
    return dict(
        watchlistId=wl.get("id"),
        name=wl.get("name"),
        createdAt=wl.get("created_at"),
        updatedAt=wl.get("updated_at"),
        symbols=[a.get("symbol") for a in assets if isinstance(a, dict) and a.get("symbol")],
    )


async def watchlists_list() -> dict[str, Any]:
    configured()
    data = await read("/watchlists", shape=list)
    if not isinstance(data, list):
        fail()
    return dict(items=[_fmt_watchlist(wl) for wl in data if isinstance(wl, dict)])


async def watchlist_get(wl_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", wl_id):
        fail("INVALID_WATCHLIST_ID", 400)
    configured()
    data = await read(f"/watchlists/{wl_id}")
    if not isinstance(data, dict):
        fail()
    return _fmt_watchlist(data)


async def watchlist_create(name: str, symbols: list[str]) -> dict[str, Any]:
    if not _WATCHLIST_NAME_RE.fullmatch(name):
        fail("INVALID_WATCHLIST_NAME", 400)
    invalid = [s for s in symbols if not _WATCHLIST_SYMBOL_RE.match(s)]
    if invalid or len(symbols) > 50:
        fail("INVALID_WATCHLIST_SYMBOLS", 400)
    configured()
    result = await mutate("/watchlists", {"name": name, "symbols": symbols})
    if not isinstance(result, dict):
        fail()
    return _fmt_watchlist(result)


async def watchlist_update(wl_id: str, name: str, symbols: list[str]) -> dict[str, Any]:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", wl_id):
        fail("INVALID_WATCHLIST_ID", 400)
    if not _WATCHLIST_NAME_RE.fullmatch(name):
        fail("INVALID_WATCHLIST_NAME", 400)
    invalid = [s for s in symbols if not _WATCHLIST_SYMBOL_RE.match(s)]
    if invalid or len(symbols) > 50:
        fail("INVALID_WATCHLIST_SYMBOLS", 400)
    configured()
    result = await mutate(f"/watchlists/{wl_id}", {"name": name, "symbols": symbols}, method="put")
    if not isinstance(result, dict):
        fail()
    return _fmt_watchlist(result)


async def watchlist_delete(wl_id: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", wl_id):
        fail("INVALID_WATCHLIST_ID", 400)
    configured()
    await mutate(f"/watchlists/{wl_id}", method="delete", shape=type(None))


async def watchlist_sync(name: str, symbols: list[str]) -> dict[str, Any]:
    """Find or create a watchlist by name, then replace its symbols."""
    if not _WATCHLIST_NAME_RE.fullmatch(name):
        fail("INVALID_WATCHLIST_NAME", 400)
    invalid = [s for s in symbols if not _WATCHLIST_SYMBOL_RE.match(s)]
    if invalid or len(symbols) > 50:
        fail("INVALID_WATCHLIST_SYMBOLS", 400)
    configured()
    existing = await read("/watchlists", shape=list)
    if not isinstance(existing, list):
        fail()
    match = next((wl for wl in existing if isinstance(wl, dict) and wl.get("name") == name), None)
    if match:
        result = await mutate(
            f"/watchlists/{match['id']}", {"name": name, "symbols": symbols}, method="put"
        )
    else:
        result = await mutate("/watchlists", {"name": name, "symbols": symbols})
    if not isinstance(result, dict):
        fail()
    return _fmt_watchlist(result)


_ORDER_STATUS: dict[object, str] = {
    "new": "ACKNOWLEDGED",
    "accepted": "ACKNOWLEDGED",
    "pending_new": "PENDING",
    "filled": "FILLED",
    "partially_filled": "PARTIAL",
    "rejected": "REJECTED",
    "expired": "EXPIRED",
    "canceled": "CANCELLED",
}


class _OrderLeg(Protocol):
    """The ticket-leg fields order_observation binds a broker order to."""

    role: str
    instrumentId: str
    legId: str
    requestedUnits: str


def order_observation(row: dict[str, Any], item: _OrderLeg) -> dict[str, Any]:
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
    status = _ORDER_STATUS.get(row.get("status"), "UNKNOWN")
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
