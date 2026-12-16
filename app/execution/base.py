"""Executor protocol — broker-agnostic order execution interface.

The strategy produces OrderIntents; the Executor processes them against a broker.
Swap AlpacaExecutor for SimulatedExecutor for testing without changing strategy code.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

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


class Executor:
    """Base class / duck-type contract for all executors.

    Both AlpacaExecutor and SimulatedExecutor implement this interface.
    orb_worker.py depends only on this contract — never on httpx directly.
    """

    # ── Account ────────────────────────────────────────────────────────────
    async def get_account(self) -> AccountState:
        raise NotImplementedError

    # ── Calendar ───────────────────────────────────────────────────────────
    async def get_session_schedule(self, session_date: date) -> SessionSchedule | None:
        """Return SessionSchedule for session_date, or None if market closed."""
        raise NotImplementedError

    async def get_next_market_open(self, after: datetime) -> datetime:
        """Return next market open datetime (UTC) after `after`."""
        raise NotImplementedError

    # ── Orders ─────────────────────────────────────────────────────────────
    async def submit_entry(self, intent: BuyIntent) -> SubmittedOrder:
        raise NotImplementedError

    async def submit_stop(self, intent: StopIntent) -> SubmittedOrder:
        raise NotImplementedError

    async def submit_exit(self, intent: ExitIntent) -> SubmittedOrder:
        raise NotImplementedError

    async def submit_target(self, intent: TargetIntent) -> SubmittedOrder:
        """Submit a profit-target limit sell order."""
        raise NotImplementedError

    async def cancel_order(self, broker_order_id: str) -> bool:
        """Request cancellation. Returns True if request was accepted (not confirmed)."""
        raise NotImplementedError

    async def replace_stop(
        self, broker_order_id: str, stop_price: Decimal, client_order_id: str | None = None,
    ) -> SubmittedOrder:
        """Atomically move an open stop order's stop_price (broker-side replace).

        The position stays protected throughout: the old order is only replaced
        if the broker accepts the new price. Returns the replacement order.
        """
        raise NotImplementedError

    # ── State queries ───────────────────────────────────────────────────────
    async def get_order_state(self, client_order_id: str) -> OrderState | None:
        """Fetch current order state by client_order_id. Returns None if not found."""
        raise NotImplementedError

    async def get_order_state_by_broker_id(self, broker_order_id: str) -> OrderState | None:
        """Fetch current order state by broker order ID."""
        raise NotImplementedError

    async def get_symbol_holding(self, symbol: str) -> int | None:
        """Return broker position qty for symbol, or None if no position.
        Raises RuntimeError on HTTP errors (not 404)."""
        raise NotImplementedError

    async def get_all_positions(self) -> list[dict[str, Any]]:
        """Return all open broker positions as raw dicts."""
        raise NotImplementedError

    async def close_position(self, symbol: str) -> bool:
        """Close any broker position for symbol (long or short) via broker position-close API.
        Returns True if the close request was accepted. Use for shorts where submit_exit (sell)
        would over-sell; the broker handles direction automatically."""
        raise NotImplementedError

    async def get_all_orders(self, status: str = "all", limit: int = 100) -> list[dict[str, Any]]:
        """Return orders as raw dicts (for polling fallback)."""
        raise NotImplementedError

    async def get_bars(
        self,
        symbols: list[str],
        start: str,
        end: str,
        timeframe: str = "1Min",
        feed: str = "iex",
        limit: int = 500,
        adjustment: str | None = None,
    ) -> dict[str, Any]:
        """Return OHLCV bars for symbols between start and end (ISO strings).
        Result is {symbol: [Bar, ...]} — Bar objects have .open/.high/.low/.close/.volume.
        """
        raise NotImplementedError

    async def get_latest_quote(self, symbol: str, feed: str = "iex") -> dict[str, Any]:
        """Return latest NBBO quote for symbol as {bp: bid_price, ap: ask_price, ...}."""
        raise NotImplementedError

    async def get_latest_trade(self, symbol: str, feed: str = "iex") -> dict[str, Any]:
        """Return the latest trade for symbol as {p: price, s: size, t: timestamp, ...}."""
        raise NotImplementedError

    async def get_assets(self, **params: Any) -> list[dict[str, Any]]:
        """Return asset metadata dicts filtered by params."""
        raise NotImplementedError

    # ── Event subscriptions ─────────────────────────────────────────────────
    async def subscribe_trade_updates(
        self,
        on_fill: Callable[[dict[str, Any]], Awaitable[None]],
        on_terminal: Callable[[str, str, Executor], Awaitable[None]],
    ) -> None:
        """Subscribe to broker trade-update stream.
        on_fill(event_dict): called on fill/partial_fill events
        on_terminal(broker_order_id, event_type, executor): called on canceled/rejected/expired
        """
        raise NotImplementedError

    async def stop_subscriptions(self) -> None:
        """Cancel all active subscriptions gracefully."""
        raise NotImplementedError

    # ── Lifecycle ───────────────────────────────────────────────────────────
    async def __aenter__(self) -> Executor:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.stop_subscriptions()
