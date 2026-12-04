"""IBKRExecutor — Interactive Brokers broker adapter (future live trading path).

This module implements the Executor protocol using IB Gateway / TWS via the
ib_insync library (https://github.com/erdewit/ib_insync), a Python asyncio
wrapper around IB's native TWS API (EClient/EWrapper).

## IB vs Alpaca differences

| Aspect            | Alpaca                        | IB                              |
|-------------------|-------------------------------|---------------------------------|
| Connection        | REST + WebSocket              | Persistent TCP to TWS/Gateway   |
| Order IDs         | UUID client_order_id          | Integer permId + orderId        |
| Data feed         | IEX / SIP (REST)              | SMART routing + tick subscriptions |
| Auth              | API key in header             | TWS login session               |
| Bracket orders    | Single request (order_class)  | 3 linked orders (parent+child)  |
| Rate limits       | 200 req/min                   | None documented; throttled by TWS |

## Activation

IBKRExecutor is NOT active in this release. To enable:
1. Install: pip install ib_insync==0.9.86
2. Set IBKR_GATEWAY_HOST, IBKR_GATEWAY_PORT_PAPER, IBKR_CLIENT_ID, IBKR_ACCOUNT_ID
3. Set ALTOGUARDA_LIVE_EXECUTION_ENABLED=true (requires separate authorization gate)
4. Replace AlpacaExecutor with IBKRExecutor in orb_worker run_session()

The strategy code (orb_worker.py) is broker-agnostic — only the executor changes.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime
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
    TargetIntent,
)

logger = logging.getLogger(__name__)

try:
    import ib_insync as _ib_insync  # type: ignore[import]  # noqa: F401

    IB_AVAILABLE = True
    del _ib_insync  # only imported for availability check
except ImportError:
    IB_AVAILABLE = False
    logger.debug(
        "ib_insync not installed — IBKRExecutor will raise NotImplementedError on all calls"
    )


class IBKRExecutor(Executor):
    """Interactive Brokers executor implementing the Executor protocol.

    Uses ib_insync (asyncio wrapper for TWS API) to route orders through IB.
    All methods raise NotImplementedError until ib_insync is installed and
    the connection parameters are configured.

    Connection lifecycle:
        async with IBKRExecutor() as executor:
            # ib.connect() called in __aenter__
            await executor.get_account()
            # ib.disconnect() called in __aexit__

    IB Gateway must be running and accepting connections on the configured port.
    Paper trading uses port 7498 (Gateway) or 7497 (TWS).
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 7498,
        client_id: int = 1,
        account_id: str = "",
    ) -> None:
        self._host = host
        self._port = port
        self._client_id = client_id
        self._account_id = account_id
        self._ib: Any = None  # ib_insync.IB instance when connected

    async def __aenter__(self) -> IBKRExecutor:
        if not IB_AVAILABLE:
            raise RuntimeError("ib_insync is not installed. Run: pip install ib_insync==0.9.86")
        # ib = ib_insync.IB()
        # await ib.connectAsync(self._host, self._port, clientId=self._client_id)
        # self._ib = ib
        raise NotImplementedError(
            "IBKRExecutor.__aenter__: connect to TWS/Gateway via ib_insync.IB.connectAsync()"
        )

    async def __aexit__(self, *args: object) -> None:
        if self._ib is not None:
            # self._ib.disconnect()
            pass

    async def stop_subscriptions(self) -> None:
        # self._ib.cancelMktData() for all subscribed contracts
        pass

    # ── Account ────────────────────────────────────────────────────────────

    async def get_account(self) -> AccountState:
        """IB: ib.accountSummary() returns AccountValue list; extract NetLiquidation,
        TotalCashValue, BuyingPower. Filter by self._account_id if multi-account."""
        raise NotImplementedError(
            "IBKRExecutor.get_account: use ib.accountSummary() or ib.accountValues()"
        )

    # ── Calendar ───────────────────────────────────────────────────────────

    async def get_session_schedule(self, session_date: date) -> SessionSchedule | None:
        """IB: reqContractDetails() for SPY returns tradingHours string; parse to get
        session open/close times. Alternative: use pandas_market_calendars (already installed)."""
        raise NotImplementedError(
            "IBKRExecutor.get_session_schedule: parse tradingHours from IB contract details "
            "or use pandas_market_calendars.get_calendar('NYSE').schedule()"
        )

    async def get_next_market_open(self, after: datetime) -> datetime:
        """Return the next NYSE open after `after` using pandas_market_calendars.

        No IB API call needed — pandas_market_calendars is already a project dependency.
        This is identical to AlpacaExecutor.get_next_market_open behavior.
        """
        from datetime import UTC, timedelta

        import pandas_market_calendars as mcal

        nyse = mcal.get_calendar("NYSE")
        start = after.date()
        end = start + timedelta(days=10)
        schedule = nyse.schedule(start_date=str(start), end_date=str(end))
        for _, row in schedule.iterrows():
            market_open = row["market_open"].to_pydatetime().replace(tzinfo=UTC)
            if market_open > after:
                return market_open
        # Fallback: next business day at 9:30 AM ET (UTC-5)
        from zoneinfo import ZoneInfo
        next_day = start + timedelta(days=1)
        return datetime.combine(next_day, __import__("datetime").time(9, 30), ZoneInfo("America/New_York")).astimezone(UTC)  # noqa: E501

    # ── Orders ─────────────────────────────────────────────────────────────

    async def submit_entry(self, intent: BuyIntent) -> SubmittedOrder:
        """IB: ib.placeOrder(contract, LimitOrder('BUY', qty, price)) for limit;
        MarketOrder for market. Bracket needs 3 linked orders (placeOrder 3×).
        IB uses integer orderId (ib.client.getReqId()); map to client_order_id via dict."""
        raise NotImplementedError(
            "IBKRExecutor.submit_entry: ib.placeOrder(contract, order) where order is "
            "ib_insync.LimitOrder or MarketOrder. For bracket: use bracketOrder() helper."
        )

    async def submit_stop(self, intent: StopIntent) -> SubmittedOrder:
        """IB: ib.placeOrder(contract, StopOrder('SELL', qty, stop_price))"""
        raise NotImplementedError(
            "IBKRExecutor.submit_stop: ib.placeOrder(contract, ib_insync.StopOrder(...))"
        )

    async def submit_exit(self, intent: ExitIntent) -> SubmittedOrder:
        """IB: ib.placeOrder(contract, MarketOrder('SELL', qty))"""
        raise NotImplementedError(
            "IBKRExecutor.submit_exit: ib.placeOrder(contract, ib_insync.MarketOrder(...))"
        )

    async def submit_target(self, intent: TargetIntent) -> SubmittedOrder:
        """IB: ib.placeOrder(contract, LimitOrder('SELL', qty, limit_price))"""
        raise NotImplementedError(
            "IBKRExecutor.submit_target: ib.placeOrder(contract, ib_insync.LimitOrder(...))"
        )

    async def cancel_order(self, broker_order_id: str) -> bool:
        """IB: ib.cancelOrder(trade.order) where trade is looked up by orderId.
        IB uses integer orderIds; store the orderId↔client_order_id mapping at submit time."""
        raise NotImplementedError(
            "IBKRExecutor.cancel_order: ib.cancelOrder(order) using stored orderId mapping"
        )

    # ── State queries ───────────────────────────────────────────────────────

    async def get_order_state(self, client_order_id: str) -> OrderState | None:
        """IB: look up trade by client_order_id in internal mapping; return trade.orderStatus."""
        raise NotImplementedError(
            "IBKRExecutor.get_order_state: look up ib.trades() by stored client_order_id mapping"
        )

    async def get_order_state_by_broker_id(self, broker_order_id: str) -> OrderState | None:
        """IB: look up trade by orderId (IB integer) in ib.trades()."""
        raise NotImplementedError(
            "IBKRExecutor.get_order_state_by_broker_id: search ib.trades() by orderId"
        )

    async def get_symbol_holding(self, symbol: str) -> int | None:
        """IB: ib.positions() returns Position list; filter by symbol and account."""
        raise NotImplementedError(
            "IBKRExecutor.get_symbol_holding: filter ib.positions() by contract.symbol"
        )

    async def get_all_positions(self) -> list[dict[str, Any]]:
        """IB: ib.positions() — returns Position(account, contract, position, avgCost)."""
        raise NotImplementedError(
            "IBKRExecutor.get_all_positions: convert ib.positions() to dict list"
        )

    async def get_all_orders(self, status: str = "all", limit: int = 100) -> list[dict[str, Any]]:
        """IB: ib.reqAllOpenOrders() for open; completed orders via reqCompletedOrders()."""
        raise NotImplementedError(
            "IBKRExecutor.get_all_orders: ib.reqAllOpenOrders() + ib.reqCompletedOrders()"
        )

    async def get_bars(
        self,
        symbols: list[str],
        start: str,
        end: str,
        timeframe: str = "1Min",
        feed: str = "iex",
        limit: int = 500,
    ) -> dict[str, Any]:
        """IB: reqHistoricalDataAsync(contract, endDateTime, durationStr, barSizeSetting, whatToS
        Note: IB historical data has pacing limits (10 req/sec, 60 req/10min per contract)."""
        raise NotImplementedError(
            "IBKRExecutor.get_bars: ib.reqHistoricalDataAsync() — note IB pacing limits"
        )

    async def get_latest_quote(self, symbol: str, feed: str = "iex") -> dict[str, Any]:
        """IB: reqMktData(contract, '', False, False) + await snapshot; returns Ticker."""
        raise NotImplementedError(
            "IBKRExecutor.get_latest_quote: ib.reqMktDataAsync(contract, snapshot=True)"
        )

    async def get_assets(self, **params: Any) -> list[dict[str, Any]]:
        """IB: reqContractDetails(Contract(symbol=...)) — returns ContractDetails list."""
        raise NotImplementedError(
            "IBKRExecutor.get_assets: ib.reqContractDetailsAsync(Contract(...))"
        )

    async def subscribe_trade_updates(
        self,
        on_fill: Callable[[dict[str, Any]], Awaitable[None]],
        on_terminal: Callable[[str, str, Executor], Awaitable[None]],
    ) -> None:
        """IB: register callbacks on ib.orderStatusEvent and ib.execDetailsEvent.
        IB pushes updates asynchronously; ib_insync wraps them as asyncio events."""
        raise NotImplementedError(
            "IBKRExecutor.subscribe_trade_updates: ib.orderStatusEvent += callback"
        )
