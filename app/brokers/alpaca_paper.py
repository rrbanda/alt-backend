"""AR-002/003: read-only Alpaca transport. Only the two SDK origins are reachable."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import TYPE_CHECKING, Any, NoReturn, overload

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from app.config import settings

if TYPE_CHECKING:
    from alpaca.common.rest import RESTClient
    from requests import Response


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


_ALPACA_STATUS_MAP = {
    403: "ALPACA_PERMISSION_DENIED",
    401: "ALPACA_AUTH_FAILED",
    429: "ALPACA_RATE_LIMITED",
    404: "ALPACA_RESOURCE_UNAVAILABLE",
}


def _get(client: RESTClient, path: str, params: dict[str, Any]) -> Any:
    from alpaca.common.exceptions import APIError
    from requests import ConnectionError, RequestException, Timeout

    try:
        return client.get(path, params)
    except APIError as exc:
        fail(_ALPACA_STATUS_MAP.get(exc.status_code, "ALPACA_UNAVAILABLE"))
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
