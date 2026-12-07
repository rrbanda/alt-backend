"""AlpacaExecutor — Alpaca broker implementation (Paper and Live).

All Alpaca HTTP calls live in this class only.
orb_worker.py has zero direct httpx calls after this refactor.

For Paper:  AlpacaExecutor()  — uses paper-api.alpaca.markets (default)
For Live:   AlpacaExecutor(base_url="https://api.alpaca.markets")
            Only valid when ALTOGUARDA_LIVE_EXECUTION_ENABLED=true (never from this release).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import httpx

from app.config import settings
from app.execution.base import Executor
from app.execution.intents import (
    AccountState,
    BuyIntent,
    ExitIntent,
    OrderState,
    SessionSchedule,
    StopIntent,
    SubmittedOrder,
    TargetIntent,
)

PAPER_BASE = "https://paper-api.alpaca.markets"
LIVE_BASE = "https://api.alpaca.markets"
DATA_BASE = "https://data.alpaca.markets"
ET_ZONE = __import__("zoneinfo").ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)

_ORDER_RETRY_DELAYS = (1.0, 2.0, 4.0)  # seconds; 3 attempts total


async def _post_with_retry(client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
    """POST with exponential backoff on 429/503. Respects Retry-After header.

    Critical for stop-loss placement: a single 429 without retry would leave
    a position unprotected. Order endpoints use client_order_id for idempotency
    so safe to retry — Alpaca deduplicates by client_order_id.
    """
    last_exc: Exception | None = None
    for attempt, delay in enumerate((*_ORDER_RETRY_DELAYS, None), start=1):
        try:
            r = await client.post(url, **kwargs)
            if r.status_code in (429, 503):
                is_last = delay is None
                retry_after = float(r.headers.get("Retry-After", delay or 4.0))
                logger.warning(
                    "alpaca_%s url=%s attempt=%d retry_after=%.1fs%s",
                    "rate_limited" if r.status_code == 429 else "service_unavailable",
                    url,
                    attempt,
                    retry_after,
                    " (max retries reached)" if is_last else "",
                )
                if not is_last:
                    await asyncio.sleep(retry_after)
                    continue
                # Max retries exhausted on a retriable status — raise explicitly
                # so callers see a clear error rather than a 429/503 response object.
                r.raise_for_status()
            return r
        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            # TimeoutException covers ConnectTimeout, ReadTimeout, WriteTimeout, PoolTimeout
            last_exc = exc
            if delay is not None:
                logger.warning("alpaca_network_error url=%s attempt=%d err=%s", url, attempt, exc)
                await asyncio.sleep(delay)
            else:
                raise
    if last_exc:
        raise last_exc
    raise httpx.HTTPError("max retries exceeded")


class AlpacaExecutor(Executor):
    """Implements Executor for Alpaca REST + WebSocket APIs.

    base_url defaults to Paper. Pass LIVE_BASE for live trading (separately authorized).
    The strategy code (orb_worker.py) is identical for both — only the executor changes.
    """

    def __init__(self, base_url: str = PAPER_BASE) -> None:
        self._base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            headers={
                "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
                "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
            },
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0),
        )

    async def __aenter__(self) -> AlpacaExecutor:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self._client.aclose()

    # ── Account ────────────────────────────────────────────────────────────

    async def get_account(self) -> AccountState:
        r = await self._client.get(f"{self._base}/v2/account")
        r.raise_for_status()
        d = r.json()
        return AccountState(
            id=d.get("id", ""),
            account_number=d.get("account_number", ""),
            equity=Decimal(str(d["equity"])),
            cash=Decimal(str(d["cash"])),
            buying_power=Decimal(str(d.get("buying_power", d["cash"]))),
        )

    # ── Calendar ───────────────────────────────────────────────────────────

    async def get_session_schedule(self, session_date: date) -> SessionSchedule | None:
        r = await self._client.get(
            f"{self._base}/v2/calendar",
            params={"start": session_date.isoformat(), "end": session_date.isoformat()},
        )
        r.raise_for_status()
        calendars = r.json()
        if not calendars:
            return None
        cal = calendars[0]
        oh, om = map(int, cal["open"].split(":"))
        ch, cm = map(int, cal["close"].split(":"))
        open_dt = datetime.combine(session_date, time(oh, om), ET_ZONE).astimezone(UTC)
        close_dt = datetime.combine(session_date, time(ch, cm), ET_ZONE).astimezone(UTC)
        return SessionSchedule(session_date=session_date, open_utc=open_dt, close_utc=close_dt)

    async def get_next_market_open(self, after: datetime) -> datetime:
        today = after.astimezone(ET_ZONE).date()
        end = today + timedelta(days=10)
        r = await self._client.get(
            f"{self._base}/v2/calendar",
            params={"start": today.isoformat(), "end": end.isoformat()},
        )
        r.raise_for_status()
        for cal in r.json():
            d = date.fromisoformat(cal["date"])
            oh, om = map(int, cal["open"].split(":"))
            dt = datetime.combine(d, time(oh, om), ET_ZONE).astimezone(UTC)
            if dt > after:
                return dt
        return datetime.combine(end, time(9, 30), ET_ZONE).astimezone(UTC)

    # ── Orders ─────────────────────────────────────────────────────────────

    async def submit_entry(self, intent: BuyIntent) -> SubmittedOrder:
        is_market = getattr(intent, "order_type", "limit") == "market"
        stop_p = getattr(intent, "stop_price", None)
        target_p = getattr(intent, "take_profit_price", None)
        is_bracket = stop_p is not None and target_p is not None

        body: dict[str, Any] = {
            "symbol": intent.symbol,
            "qty": str(intent.quantity),
            "side": "buy",
            "type": "market" if is_market else "limit",
            "time_in_force": "day",
            "client_order_id": intent.client_order_id,
        }
        if not is_market:
            body["limit_price"] = str(intent.limit_price)
        if is_bracket:
            # Bracket order: entry + stop-loss + take-profit in one request.
            # Eliminates the OCA group problem — Alpaca natively handles the
            # cancel-on-fill relationship between stop and target legs.
            body["order_class"] = "bracket"
            body["take_profit"] = {"limit_price": str(target_p)}
            body["stop_loss"] = {"stop_price": str(stop_p)}

        r = await _post_with_retry(self._client, f"{self._base}/v2/orders", json=body)
        if r.status_code == 422 and not is_market:
            vr = await self._client.get(
                f"{self._base}/v2/orders:by_client_order_id",
                params={"client_order_id": intent.client_order_id},
            )
            if vr.status_code == 200:
                d = vr.json()
                return SubmittedOrder(
                    broker_order_id=d.get("id", ""),
                    client_order_id=intent.client_order_id,
                    status=d.get("status", "new"),
                )
        r.raise_for_status()
        d = r.json()
        # Extract bracket leg IDs if this was a bracket order
        stop_bid = target_bid = ""
        if is_bracket:
            for leg in d.get("legs") or []:
                if leg.get("type") == "stop":
                    stop_bid = leg.get("id", "")
                elif leg.get("type") == "limit" and leg.get("side") == "sell":
                    target_bid = leg.get("id", "")
        return SubmittedOrder(
            broker_order_id=d.get("id", ""),
            client_order_id=d.get("client_order_id", intent.client_order_id),
            stop_broker_id=stop_bid,
            target_broker_id=target_bid,
            status=d.get("status", "new"),
        )

    async def submit_stop(self, intent: StopIntent) -> SubmittedOrder:
        body: dict[str, Any] = {
            "symbol": intent.symbol,
            "qty": str(intent.quantity),
            "side": "sell",
            "type": "stop",
            "time_in_force": "day",
            "stop_price": str(intent.stop_price),
            "client_order_id": intent.client_order_id,
        }
        if intent.oca_group:
            body["oca_group"] = intent.oca_group
            body["oca_type"] = "CANCEL_ON_FILL"
        r = await _post_with_retry(self._client, f"{self._base}/v2/orders", json=body)
        if r.status_code == 422:
            # Idempotent: order may already exist — verify before treating as failure
            vr = await self._client.get(
                f"{self._base}/v2/orders:by_client_order_id",
                params={"client_order_id": intent.client_order_id},
            )
            if vr.status_code == 200:
                d = vr.json()
                return SubmittedOrder(
                    broker_order_id=d.get("id", ""),
                    client_order_id=intent.client_order_id,
                    status=d.get("status", "new"),
                )
        r.raise_for_status()
        d = r.json()
        return SubmittedOrder(
            broker_order_id=d.get("id", ""),
            client_order_id=intent.client_order_id,
            status=d.get("status", "new"),
        )

    async def submit_exit(self, intent: ExitIntent) -> SubmittedOrder:
        r = await _post_with_retry(
            self._client,
            f"{self._base}/v2/orders",
            json={
                "symbol": intent.symbol,
                "qty": str(intent.quantity),
                "side": "sell",
                "type": "market",
                "time_in_force": "day",
                "client_order_id": intent.client_order_id,
            },
        )
        if r.status_code == 422:
            vr = await self._client.get(
                f"{self._base}/v2/orders:by_client_order_id",
                params={"client_order_id": intent.client_order_id},
            )
            if vr.status_code == 200:
                d = vr.json()
                return SubmittedOrder(
                    broker_order_id=d.get("id", ""),
                    client_order_id=intent.client_order_id,
                    status=d.get("status", "new"),
                )
        r.raise_for_status()
        d = r.json()
        return SubmittedOrder(
            broker_order_id=d.get("id", ""),
            client_order_id=intent.client_order_id,
            status=d.get("status", "new"),
        )

    async def submit_target(self, intent: TargetIntent) -> SubmittedOrder:
        body: dict[str, Any] = {
            "symbol": intent.symbol,
            "qty": str(intent.quantity),
            "side": "sell",
            "type": "limit",
            "time_in_force": "day",
            "limit_price": str(intent.limit_price),
            "client_order_id": intent.client_order_id,
        }
        if intent.oca_group:
            body["oca_group"] = intent.oca_group
            body["oca_type"] = "CANCEL_ON_FILL"
        r = await _post_with_retry(self._client, f"{self._base}/v2/orders", json=body)
        if r.status_code == 422:
            vr = await self._client.get(
                f"{self._base}/v2/orders:by_client_order_id",
                params={"client_order_id": intent.client_order_id},
            )
            if vr.status_code == 200:
                d = vr.json()
                return SubmittedOrder(
                    broker_order_id=d.get("id", ""),
                    client_order_id=intent.client_order_id,
                    status=d.get("status", "new"),
                )
        r.raise_for_status()
        d = r.json()
        return SubmittedOrder(
            broker_order_id=d.get("id", ""),
            client_order_id=intent.client_order_id,
            status=d.get("status", "new"),
        )

    async def cancel_order(self, broker_order_id: str) -> bool:
        r = await self._client.delete(f"{self._base}/v2/orders/{broker_order_id}")
        return r.status_code in (200, 204)

    # ── State queries ───────────────────────────────────────────────────────

    async def get_order_state(self, client_order_id: str) -> OrderState | None:
        r = await self._client.get(
            f"{self._base}/v2/orders:by_client_order_id",
            params={"client_order_id": client_order_id},
        )
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return self._order_state_from_dict(r.json(), client_order_id=client_order_id)

    async def get_order_state_by_broker_id(self, broker_order_id: str) -> OrderState | None:
        r = await self._client.get(f"{self._base}/v2/orders/{broker_order_id}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        d = r.json()
        return self._order_state_from_dict(d, client_order_id=d.get("client_order_id", ""))

    @staticmethod
    def _order_state_from_dict(d: dict[str, Any], client_order_id: str = "") -> OrderState:
        avg_str = d.get("filled_avg_price")
        return OrderState(
            broker_order_id=d.get("id", ""),
            client_order_id=client_order_id or d.get("client_order_id", ""),
            status=d.get("status", ""),
            filled_qty=int(float(d.get("filled_qty", 0) or 0)),
            avg_price=Decimal(str(avg_str)) if avg_str and float(avg_str) > 0 else None,
            planned_qty=int(float(d.get("qty", 0) or 0)),
        )

    async def get_symbol_holding(self, symbol: str) -> int | None:
        r = await self._client.get(f"{self._base}/v2/positions/{symbol}")
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise RuntimeError(f"positions/{symbol} returned HTTP {r.status_code}")
        return int(float(r.json().get("qty", 0) or 0))

    async def get_all_positions(self) -> list[dict[str, Any]]:
        r = await self._client.get(f"{self._base}/v2/positions")
        r.raise_for_status()
        return list(r.json())

    async def close_position(self, symbol: str) -> bool:
        """Close any broker position for symbol via Alpaca's position-close API.

        Works for both long (submits a sell) and short (submits a buy-to-cover).
        Returns True if Alpaca accepted the close order.
        """
        r = await self._client.delete(f"{self._base}/v2/positions/{symbol}")
        return r.status_code in (200, 204)

    async def get_all_orders(self, status: str = "all", limit: int = 100) -> list[dict[str, Any]]:
        r = await self._client.get(
            f"{self._base}/v2/orders",
            params={"status": status, "limit": limit},
        )
        if r.status_code != 200:
            return []
        return list(r.json())

    # ── Market data (bars) — still on AlpacaExecutor for universe building ──

    async def get_bars(
        self,
        symbols: list[str],
        start: str,
        end: str,
        timeframe: str = "1Day",
        feed: str = "iex",
        limit: int = 50,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch historical bars from Alpaca data API."""
        params: dict[str, Any] = {
            "symbols": ",".join(symbols),
            "timeframe": timeframe,
            "start": start,
            "end": end,
            "feed": feed,
            "limit": limit,
            "sort": "asc",
        }
        result: dict[str, list[dict[str, Any]]] = {s: [] for s in symbols}
        next_token: str | None = None
        while True:
            if next_token:
                params["page_token"] = next_token
            r = await self._client.get(f"{DATA_BASE}/v2/stocks/bars", params=params)
            if r.status_code == 429:
                await asyncio.sleep(1)
                continue
            r.raise_for_status()
            body = r.json()
            for sym, bars in body.get("bars", {}).items():
                result.setdefault(sym, []).extend(bars)
            next_token = body.get("next_page_token")
            if not next_token:
                break
        return result

    async def get_assets(self, **params: Any) -> list[dict[str, Any]]:
        r = await self._client.get(f"{self._base}/v2/assets", params=params)
        r.raise_for_status()
        return list(r.json())

    async def get_latest_quote(self, symbol: str, feed: str = "iex") -> dict[str, Any]:
        r = await self._client.get(
            f"{DATA_BASE}/v2/stocks/{symbol}/quotes/latest",
            params={"feed": feed},
        )
        r.raise_for_status()
        return dict(r.json().get("quote", {}))

    # ── Event subscriptions ─────────────────────────────────────────────────

    async def subscribe_trade_updates(
        self,
        on_fill: Callable[[dict[str, Any]], Awaitable[None]],
        on_terminal: Callable[[str, str, AlpacaExecutor], Awaitable[None]],
    ) -> None:
        """Long-running coroutine: connects to Alpaca trade-update WebSocket and blocks.

        Callers wrap this in asyncio.create_task() so they can cancel it cleanly.
        Falls back to polling if alpaca-py is unavailable.
        """
        executor = self
        try:
            from alpaca.trading.stream import TradingStream
        except ImportError:
            logger.warning("alpaca-py not installed — no trade-update WebSocket stream")
            return

        # paper=True when using paper-api.alpaca.markets; paper=False for live.
        is_paper = "paper-api" in self._base
        ts = TradingStream(settings.ALPACA_KEY_ID, settings.ALPACA_SECRET_KEY, paper=is_paper)

        async def _handler(data: Any) -> None:
            try:
                event = getattr(data, "event", None)
                if event in ("fill", "partial_fill"):
                    order = data.order
                    qty = getattr(data, "qty", None) or getattr(order, "filled_qty", 0)
                    price = getattr(data, "price", None) or getattr(order, "filled_avg_price", "0")
                    await on_fill(
                        {
                            "order": {"id": str(order.id)},
                            "qty": str(qty),
                            "price": str(price),
                            "event": event,
                        }
                    )
                elif event in ("canceled", "expired", "rejected"):
                    await on_terminal(str(data.order.id), event, executor)
            except Exception as exc:
                logger.error(
                    "trade_update_handler_error event=%s err=%s", getattr(data, "event", "?"), exc
                )

        ts.subscribe_trade_updates(_handler)
        logger.info("trade_updates_stream_starting")
        try:
            await ts._run_forever()
        except asyncio.CancelledError:
            logger.info("trade_updates_stream_stopped")

    async def stop_subscriptions(self) -> None:
        pass  # Subscription task is managed by the caller (create_task / cancel)
