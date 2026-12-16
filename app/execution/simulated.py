"""SimulatedExecutor — deterministic test implementation.

Enables running run_session() against historical data without touching Alpaca.
Inject via: orb_worker.run_session(session_date, executor=SimulatedExecutor())

No network calls. All order state is managed in-process dictionaries.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from app.execution.base import Executor
from app.execution.intents import (
    AccountState,
    BuyIntent,
    ExitIntent,
    OrderState,
    SessionSchedule,
    StopIntent,
    SubmittedOrder,
)

ET_ZONE = __import__("zoneinfo").ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)


class SimulatedExecutor(Executor):
    """Deterministic broker for testing. No network calls.

    Test helpers (simulate_fill, simulate_cancel, simulate_stop_trigger)
    allow driving the state machine from test code.
    """

    def __init__(
        self,
        equity: Decimal = Decimal("25000"),
        account_id: str = "test-sim-account",
    ) -> None:
        self.equity = equity
        self.account_id = account_id
        # Both dicts point to the SAME order dict — indexed by two keys
        self.orders: dict[str, dict[str, Any]] = {}  # client_order_id → order state
        self.broker_orders: dict[str, dict[str, Any]] = {}  # broker_order_id → same dict
        self.submissions: list[dict[str, Any]] = []  # all submitted payloads
        self.deleted_order_ids: list[str] = []
        self.replaced_order_ids: list[str] = []
        self._counter = 0
        self._fill_callbacks: list[Callable[..., Any]] = []
        self._terminal_callbacks: list[Callable[..., Any]] = []

    def _new_broker_id(self) -> str:
        self._counter += 1
        return f"sim-broker-{self._counter:04d}"

    def _register(self, intent_cid: str, payload: dict[str, Any]) -> SubmittedOrder:
        bid = self._new_broker_id()
        order = {
            "id": bid,
            "client_order_id": intent_cid,
            "status": "new",
            "filled_qty": 0,
            "filled_avg_price": None,
            **payload,
        }
        self.orders[intent_cid] = order
        self.broker_orders[bid] = order
        self.submissions.append(payload)
        return SubmittedOrder(broker_order_id=bid, client_order_id=intent_cid, status="new")

    # ── Account ────────────────────────────────────────────────────────────

    async def get_account(self) -> AccountState:
        return AccountState(
            id=self.account_id,
            account_number="SIM001",
            equity=self.equity,
            cash=self.equity,
            buying_power=self.equity * 2,
        )

    # ── Calendar ───────────────────────────────────────────────────────────

    async def get_session_schedule(self, session_date: date) -> SessionSchedule | None:
        if datetime.combine(session_date, time(), ET_ZONE).weekday() >= 5:
            return None
        open_dt = datetime.combine(session_date, time(9, 30), ET_ZONE).astimezone(UTC)
        close_dt = datetime.combine(session_date, time(16, 0), ET_ZONE).astimezone(UTC)
        return SessionSchedule(session_date=session_date, open_utc=open_dt, close_utc=close_dt)

    async def get_next_market_open(self, after: datetime) -> datetime:
        d = after.astimezone(ET_ZONE).date() + timedelta(days=1)
        for _ in range(10):
            if d.weekday() < 5:
                return datetime.combine(d, time(8, 0), ET_ZONE).astimezone(UTC)
            d += timedelta(days=1)
        return after + timedelta(days=3)

    # ── Orders ─────────────────────────────────────────────────────────────

    async def submit_entry(self, intent: BuyIntent) -> SubmittedOrder:
        return self._register(
            intent.client_order_id,
            {
                "symbol": intent.symbol,
                "qty": str(intent.quantity),
                "side": "buy",
                "type": "limit",
                "limit_price": str(intent.limit_price),
            },
        )

    async def submit_stop(self, intent: StopIntent) -> SubmittedOrder:
        return self._register(
            intent.client_order_id,
            {
                "symbol": intent.symbol,
                "qty": str(intent.quantity),
                "side": "sell",
                "type": "stop",
                "stop_price": str(intent.stop_price),
            },
        )

    async def submit_exit(self, intent: ExitIntent) -> SubmittedOrder:
        return self._register(
            intent.client_order_id,
            {
                "symbol": intent.symbol,
                "qty": str(intent.quantity),
                "side": "sell",
                "type": "market",
            },
        )

    async def cancel_order(self, broker_order_id: str) -> bool:
        self.deleted_order_ids.append(broker_order_id)
        order = self.broker_orders.get(broker_order_id)
        if order and order["status"] not in ("filled", "canceled"):
            order["status"] = "canceled"
            return True
        return False

    async def replace_stop(
        self, broker_order_id: str, stop_price: Decimal, client_order_id: str | None = None,
    ) -> SubmittedOrder:
        old = self.broker_orders.get(broker_order_id)
        if not old or old["status"] in ("filled", "canceled", "replaced"):
            raise RuntimeError(f"cannot replace order {broker_order_id}: not open")
        new = self._register(
            client_order_id or f"{old['client_order_id']}-r",
            {
                **{k: old[k] for k in ("symbol", "qty", "side", "type")},
                "stop_price": str(stop_price),
            },
        )
        old["status"] = "replaced"
        old["replaced_by"] = new.broker_order_id      # as Alpaca reports it
        self.replaced_order_ids.append(broker_order_id)
        return new

    # ── State queries ───────────────────────────────────────────────────────

    async def get_order_state(self, client_order_id: str) -> OrderState | None:
        order = self.orders.get(client_order_id)
        if not order:
            return None
        return self._to_order_state(order, client_order_id)

    async def get_order_state_by_broker_id(self, broker_order_id: str) -> OrderState | None:
        order = self.broker_orders.get(broker_order_id)
        if not order:
            return None
        return self._to_order_state(order, order.get("client_order_id", ""))

    @staticmethod
    def _to_order_state(order: dict[str, Any], client_order_id: str) -> OrderState:
        avg = order.get("filled_avg_price")
        raw_qty = order.get("qty", 0)
        return OrderState(
            broker_order_id=order["id"],
            client_order_id=client_order_id,
            status=order["status"],
            filled_qty=int(order.get("filled_qty", 0) or 0),
            avg_price=Decimal(str(avg)) if avg else None,
            planned_qty=int(float(raw_qty)) if raw_qty else 0,
            replaced_by=order.get("replaced_by") or "",
        )

    async def get_symbol_holding(self, symbol: str) -> int | None:
        return None  # simulated: no unrelated holdings

    async def get_all_positions(self) -> list[dict[str, Any]]:
        return []

    async def get_all_orders(self, status: str = "all", limit: int = 100) -> list[dict[str, Any]]:
        return list(self.broker_orders.values())[:limit]

    # ── Bars / market data stubs ────────────────────────────────────────────

    async def get_bars(
        self,
        symbols: list[str],
        start: str,
        end: str,
        timeframe: str = "1Day",
        feed: str = "iex",
        limit: int = 50,
        adjustment: str | None = None,
    ) -> dict[str, Any]:
        return {s: [] for s in symbols}

    async def get_assets(self, **params: Any) -> list[dict[str, Any]]:
        return []

    async def get_latest_quote(self, symbol: str, feed: str = "iex") -> dict[str, Any]:
        return {}

    async def get_latest_trade(self, symbol: str, feed: str = "iex") -> dict[str, Any]:
        return {}

    # ── Event subscriptions ─────────────────────────────────────────────────

    async def subscribe_trade_updates(self, on_fill: Any, on_terminal: Any) -> None:
        """Long-running coroutine: registers callbacks and blocks until cancelled.

        Test code drives fills via simulate_fill() / simulate_cancel() helpers;
        those don't trigger callbacks automatically — call on_fill/on_terminal
        directly from test code if you need event-driven behavior.
        """
        self._fill_callbacks.append(on_fill)
        self._terminal_callbacks.append(on_terminal)
        try:
            await asyncio.Future()  # block until cancelled
        except asyncio.CancelledError:
            pass

    async def stop_subscriptions(self) -> None:
        self._fill_callbacks.clear()
        self._terminal_callbacks.clear()

    # ── Test helpers ────────────────────────────────────────────────────────

    def simulate_fill(self, client_order_id: str, qty: int, avg_price: Decimal) -> None:
        """Mark an order as filled with cumulative qty and avg_price."""
        order = self.orders.get(client_order_id, {})
        order["filled_qty"] = qty
        order["filled_avg_price"] = str(avg_price)
        planned = int(float(order.get("qty", qty) or qty))
        order["status"] = "filled" if qty >= planned else "partially_filled"

    def simulate_cancel(self, client_order_id: str, partial_fill: int = 0) -> None:
        """Mark an order as canceled, optionally with partial fills."""
        order = self.orders.get(client_order_id, {})
        if partial_fill > 0:
            order["filled_qty"] = partial_fill
            if not order.get("filled_avg_price"):
                order["filled_avg_price"] = (
                    order.get("limit_price") or order.get("stop_price") or "100"
                )
        order["status"] = "canceled"

    def simulate_stop_trigger(self, client_order_id: str, fill_price: Decimal) -> None:
        """Simulate a stop-market order triggering and filling."""
        order = self.orders.get(client_order_id, {})
        if order and order.get("type") == "stop":
            order["filled_qty"] = int(float(order.get("qty", 0) or 0))
            order["filled_avg_price"] = str(fill_price)
            order["status"] = "filled"

    def find_submissions_for(
        self,
        symbol: str,
        side: str | None = None,
        type_: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            s
            for s in self.submissions
            if s.get("symbol") == symbol
            and (side is None or s.get("side") == side)
            and (type_ is None or s.get("type") == type_)
        ]
