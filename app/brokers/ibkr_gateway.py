"""IBKR Client Portal Web API (CPAPI) — low-level HTTP transport.

Scoped exclusively to the local IBKR gateway process (default localhost:5000).
The gateway always presents a self-signed TLS certificate, so verify=False is
intentional and limited to this module's client only.

Design constraints:
  - No retry logic here. Callers decide retry strategy.
  - No business logic. Pure transport + error classification.
  - Two-step order confirm loop is handled transparently in place_orders().
  - All requests are logged at DEBUG. Warnings from IBKR are logged at WARNING.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_API_PREFIX = "/v1/api"

# IBKR market data field codes (reference — used by callers, not this module).
FIELD_LAST = 31
FIELD_BID = 84
FIELD_ASK = 86
FIELD_BID_SIZE = 85
FIELD_ASK_SIZE = 88
FIELD_OPEN = 7295
FIELD_PREV_CLOSE = 7296


# ---------------------------------------------------------------------------
# Typed exceptions
# ---------------------------------------------------------------------------


class IbkrError(Exception):
    """Base class for all IBKR gateway errors."""


class IbkrAuthError(IbkrError):
    """Gateway session is not authenticated or credentials were rejected."""


class IbkrOrderError(IbkrError):
    """Order placement, modification, or cancellation was rejected by IBKR."""

    def __init__(self, message: str, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code


class IbkrTransportError(IbkrError):
    """Network-level failure reaching the local gateway (timeout, refused)."""


class IbkrConfirmError(IbkrError):
    """The two-step confirm step of an order placement failed."""


# ---------------------------------------------------------------------------
# Gateway client
# ---------------------------------------------------------------------------


class IbkrGateway:
    """Async REST client for the IBKR Client Portal Web API gateway.

    Usage (async context manager — preferred):
        async with IbkrGateway() as gw:
            ok = await gw.auth_status()
            accounts = await gw.get_accounts()

    Usage (manual lifecycle):
        gw = IbkrGateway(host="ibkr-gateway", port=5000)
        try:
            ...
        finally:
            await gw.close()
    """

    def __init__(self, host: str = "localhost", port: int = 5000) -> None:
        self._base = f"https://{host}:{port}{_API_PREFIX}"
        # verify=False: IBKR gateway always uses a self-signed cert.
        # This client must only ever connect to the local gateway — never
        # to external IBKR servers directly.
        self._client = httpx.AsyncClient(
            verify=False,
            follow_redirects=False,
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0),
        )

    async def __aenter__(self) -> IbkrGateway:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self._client.aclose()

    async def close(self) -> None:
        await self._client.aclose()

    # ── Low-level transport ─────────────────────────────────────────────────

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET a CPAPI endpoint. Returns parsed JSON (dict or list)."""
        url = self._base + path
        logger.debug("ibkr_get path=%s params=%s", path, params)
        try:
            r = await self._client.get(url, params=params or {})
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise IbkrTransportError(f"GET {path} transport error: {exc}") from exc
        _raise_for_auth(r, path)
        _raise_for_status(r, path)
        return r.json()

    async def post(self, path: str, json: Any = None) -> Any:
        """POST to a CPAPI endpoint. Returns parsed JSON."""
        url = self._base + path
        logger.debug("ibkr_post path=%s", path)
        try:
            r = await self._client.post(url, json=json)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise IbkrTransportError(f"POST {path} transport error: {exc}") from exc
        _raise_for_auth(r, path)
        _raise_for_status(r, path)
        return r.json()

    async def delete(self, path: str) -> bool:
        """DELETE a CPAPI resource (order cancel). Returns True if accepted."""
        url = self._base + path
        logger.debug("ibkr_delete path=%s", path)
        try:
            r = await self._client.delete(url)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise IbkrTransportError(f"DELETE {path} transport error: {exc}") from exc
        _raise_for_auth(r, path)
        # 200/204 = cancelled; 404 = already gone — both acceptable for cancel.
        if r.status_code not in (200, 204, 404):
            raise IbkrOrderError(f"DELETE {path} returned HTTP {r.status_code}", r.status_code)
        return r.status_code in (200, 204)

    # ── Session management ──────────────────────────────────────────────────

    async def auth_status(self) -> bool:
        """Return True if the gateway session is currently authenticated."""
        try:
            data = await self.get("/iserver/auth/status")
            authenticated = bool(data.get("authenticated"))
            logger.debug("ibkr_auth_status authenticated=%s", authenticated)
            return authenticated
        except (IbkrTransportError, IbkrAuthError, IbkrOrderError):
            return False

    async def tickle(self) -> bool:
        """Keepalive ping. Must be called every ~55 seconds to hold the session.

        Returns True on success, False on any failure. Never raises.
        """
        try:
            await self.get("/tickle")
            logger.debug("ibkr_tickle ok")
            return True
        except (IbkrTransportError, IbkrAuthError, IbkrOrderError) as exc:
            logger.warning("ibkr_tickle_failed err=%s", exc)
            return False

    async def reauthenticate(self) -> None:
        """Ask the gateway to re-authenticate. Raises IbkrAuthError on failure."""
        try:
            data = await self.post("/iserver/reauthenticate")
        except IbkrOrderError as exc:
            raise IbkrAuthError(f"Reauthenticate rejected: {exc}") from exc
        if not data.get("authenticated"):
            raise IbkrAuthError("Reauthenticate completed but session still unauthenticated")
        logger.info("ibkr_reauthenticate ok")

    # ── Account ─────────────────────────────────────────────────────────────

    async def get_accounts(self) -> list[dict]:
        """Return all portfolio accounts visible to the authenticated session."""
        result = await self.get("/portfolio/accounts")
        if not isinstance(result, list):
            raise IbkrError(f"Expected list from /portfolio/accounts, got {type(result).__name__}")
        return result

    async def get_account_summary(self, account_id: str) -> dict:
        """Return account summary for account_id (equity, cash, buying power)."""
        result = await self.get(f"/portfolio/{account_id}/summary")
        if not isinstance(result, dict):
            raise IbkrError(f"Expected dict from account summary, got {type(result).__name__}")
        return result

    async def get_positions(self, account_id: str, page: int = 0) -> list[dict]:
        """Return one page of positions. Increment page until an empty list is returned."""
        result = await self.get(f"/portfolio/{account_id}/positions/{page}")
        if not isinstance(result, list):
            raise IbkrError(f"Expected list from positions, got {type(result).__name__}")
        return result

    # ── Instrument lookup ───────────────────────────────────────────────────

    async def search_conid(self, symbol: str) -> list[dict]:
        """Search for contract definitions matching symbol (secType=STK).

        Returns a list of matching contracts. Each has 'conid' (int) and
        'description', 'companyName', 'sections' fields. Filter to US equity
        on a primary exchange before using the conid.
        """
        result = await self.get(
            "/iserver/secdef/search",
            params={"symbol": symbol, "name": "false", "secType": "STK"},
        )
        if not isinstance(result, list):
            raise IbkrError(f"Expected list from secdef search for {symbol!r}")
        return result

    async def get_contract_details(self, conid: int) -> dict:
        """Return full contract details for a known conid."""
        result = await self.get(f"/iserver/contract/{conid}/info")
        if not isinstance(result, dict):
            raise IbkrError(f"Expected dict from contract info for conid={conid}")
        return result

    # ── Orders ──────────────────────────────────────────────────────────────

    async def get_live_orders(self, filters: str = "submitted,filled,cancelled") -> dict:
        """Return the live order monitor result for the current session.

        The returned dict has an 'orders' key with a list of order dicts.
        """
        result = await self.get("/iserver/account/orders", params={"filters": filters})
        if not isinstance(result, dict):
            raise IbkrError(f"Expected dict from live orders, got {type(result).__name__}")
        return result

    async def get_order_status(self, order_id: str) -> dict:
        """Return current status of a single order by its IBKR broker order ID."""
        result = await self.get(f"/iserver/account/order/status/{order_id}")
        if not isinstance(result, dict):
            raise IbkrError(f"Expected dict from order status for {order_id!r}")
        return result

    async def place_orders(self, account_id: str, orders: list[dict]) -> list[dict]:
        """Place one or more orders with automatic two-step confirm loop.

        IBKR CPAPI returns either:
          (a) {"order_id": "...", "order_status": "Submitted"} — placement succeeded.
          (b) {"id": "reply-token", "message": ["Risk warning: ..."]} — confirm required.

        This method handles (b) automatically. All IBKR risk warnings are logged
        at WARNING for audit visibility and then auto-confirmed. After confirmation
        the final order_id list is returned.

        Raises:
          IbkrOrderError   if IBKR rejects the order outright (HTTP 4xx).
          IbkrConfirmError if the confirm step itself fails.
          IbkrTransportError if the gateway is unreachable.
        """
        result = await self.post(f"/iserver/account/{account_id}/orders", json={"orders": orders})
        if not isinstance(result, list):
            raise IbkrOrderError(
                f"Expected list from place_orders, got {type(result).__name__}: {result!r}"
            )
        return await _resolve_confirms(self, result)

    async def cancel_order(self, account_id: str, order_id: str) -> bool:
        """Cancel an order by its IBKR broker order ID.

        Returns True if cancellation was accepted (200/204).
        Returns False if the order was already gone (404) — idempotent.
        """
        return await self.delete(f"/iserver/account/{account_id}/order/{order_id}")

    # ── Market data ─────────────────────────────────────────────────────────

    async def get_market_snapshot(self, conids: list[int], fields: list[int]) -> list[dict]:
        """Fetch a market data snapshot for one or more conids.

        conids: list of IBKR contract IDs.
        fields: list of IBKR field codes (see FIELD_* constants in this module).

        Note: IBKR requires a prior market data subscription for each conid.
        A first call may return empty/delayed data while subscription is initiated;
        retry after ~1 second in that case.
        """
        result = await self.get(
            "/iserver/marketdata/snapshot",
            params={
                "conids": ",".join(str(c) for c in conids),
                "fields": ",".join(str(f) for f in fields),
            },
        )
        if not isinstance(result, list):
            raise IbkrError(f"Expected list from market snapshot, got {type(result).__name__}")
        return result

    async def subscribe_market_data(self, conid: int) -> None:
        """Subscribe to live market data for a conid (required before snapshot)."""
        # CPAPI market data subscription is a GET that initiates the subscription.
        # Errors here are non-fatal — snapshot calls will retry the subscription implicitly.
        try:
            await self.get(f"/iserver/marketdata/{conid}/unsubscribe")
        except (IbkrOrderError, IbkrTransportError):
            pass
        try:
            await self.get(
                "/iserver/marketdata/snapshot",
                params={"conids": str(conid), "fields": str(FIELD_LAST)},
            )
        except (IbkrOrderError, IbkrTransportError):
            pass


# ---------------------------------------------------------------------------
# Two-step confirm loop (module-level to stay off the class)
# ---------------------------------------------------------------------------


async def _resolve_confirms(gw: IbkrGateway, results: list[dict]) -> list[dict]:
    """Recursively walk IBKR's confirm chain until all items have order_id."""
    final: list[dict] = []
    for item in results:
        if "order_id" in item:
            final.append(item)
            continue
        reply_id = item.get("id")
        if not reply_id:
            raise IbkrOrderError(f"Order response has neither 'order_id' nor reply 'id': {item!r}")
        messages = item.get("message", [])
        if messages:
            logger.warning("ibkr_order_warnings reply_id=%s messages=%s", reply_id, messages)
        confirmed = await _send_confirm(gw, reply_id)
        final.extend(await _resolve_confirms(gw, confirmed))
    return final


async def _send_confirm(gw: IbkrGateway, reply_id: str) -> list[dict]:
    """POST the confirmation for a pending order placement."""
    logger.debug("ibkr_confirm reply_id=%s", reply_id)
    try:
        result = await gw.post(f"/iserver/reply/{reply_id}", json={"confirmed": True})
    except IbkrOrderError as exc:
        raise IbkrConfirmError(
            f"Confirm step for reply_id={reply_id!r} was rejected: {exc}"
        ) from exc
    if not isinstance(result, list):
        raise IbkrConfirmError(
            f"Confirm for reply_id={reply_id!r} returned unexpected shape: {result!r}"
        )
    return result


# ---------------------------------------------------------------------------
# HTTP status helpers (module-level)
# ---------------------------------------------------------------------------


def _raise_for_auth(r: httpx.Response, path: str) -> None:
    if r.status_code in (401, 403):
        raise IbkrAuthError(f"IBKR gateway auth error on {path}: HTTP {r.status_code}")


def _raise_for_status(r: httpx.Response, path: str) -> None:
    if r.status_code >= 400:
        try:
            body = r.json()
        except Exception:
            body = r.text
        raise IbkrOrderError(
            f"IBKR gateway error on {path}: HTTP {r.status_code} — {body}",
            r.status_code,
        )
