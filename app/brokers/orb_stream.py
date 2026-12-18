"""ALT-ORB-01 real-time market data stream — IEX only, 30-symbol WebSocket cap.

Paper accounts receive IEX data only (no SIP). RVOL numerator and denominator
must both use IEX opening volume — never mix feeds.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import httpx

if TYPE_CHECKING:
    from websockets.asyncio.client import ClientConnection

ET = ZoneInfo("America/New_York")
IEX_WS_URL = "wss://stream.data.alpaca.markets/v2/iex"
SIP_WS_URL = "wss://stream.data.alpaca.markets/v2/sip"  # requires Algo Trader Plus + live account
DATA_REST = "https://data.alpaca.markets"
_OR_START = time(9, 30, 0)
_OR_END = time(9, 35, 0)  # exclusive

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class Trade:
    symbol: str
    price: Decimal
    size: int
    timestamp: datetime  # always timezone-aware UTC


@dataclass
class Bar:
    symbol: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    timestamp: datetime


@dataclass
class OROpeningRange:
    symbol: str
    or_open: Decimal
    or_high: Decimal
    or_low: Decimal
    or_close: Decimal
    or_volume: int
    observed_at: datetime
    is_bullish: bool  # or_close > or_open
    trade_count: int


@dataclass
class BreakoutEvent:
    symbol: str
    trigger_price: Decimal
    trigger_time: datetime
    observed_at: datetime
    or_high: Decimal
    or_rank: int | None = None  # RVOL rank from frozen candidate list


# ---------------------------------------------------------------------------
# Stream
# ---------------------------------------------------------------------------


class ORBStream:
    """Real-time IEX trade stream for opening-range observation and breakout detection.

    One instance per trading session. The worker calls finalize_opening_range()
    at 09:35:30 ET for each symbol, then continuously monitors for crossings.
    """

    def __init__(
        self,
        symbols: list[str],
        api_key: str,
        api_secret: str,
        on_breakout: Callable[[BreakoutEvent], Awaitable[None]],
        on_range_update: Callable[[str, "OROpeningRange"], Awaitable[None]] | None = None,
        ws_url: str = IEX_WS_URL,  # pass SIP_WS_URL for live trading with Algo Trader Plus
        symbol_cap: int = 30,  # IEX: 30, SIP: unlimited
        on_status: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        if len(symbols) > symbol_cap:
            raise ValueError(f"SYMBOL_CAP_EXCEEDED: {len(symbols)} > {symbol_cap}")
        self._symbols: list[str] = list(symbols)
        self._handler_error_types: set[str] = set()  # first of each type logged at WARNING
        self._ws_url = ws_url
        self._api_key = api_key
        self._api_secret = api_secret
        self._on_breakout = on_breakout
        self._on_range_update = on_range_update
        self._on_status = on_status  # (symbol, Alpaca status code) — halts / resumptions
        self._status_sub_pending = False
        self.status_feed_available: bool | None = None  # None until the reply arrives

        # Per-session state — reset by reset_session()
        self._accum: dict[str, dict[str, Any]] = {}  # live accumulator during OR window
        self._finalized: dict[str, OROpeningRange] = {}  # frozen after finalize
        self._prev_price: dict[str, Decimal | None] = {}
        self._armed: dict[str, bool] = {}  # True = crossing detector active
        self._session_entries: set[str] = set()  # symbols with accepted entries

        self._connected: bool = False
        self._ws: ClientConnection | None = None  # active websockets connection
        self._stop_event = asyncio.Event()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Main reconnect loop — runs until stop() is called."""
        delay = 1.0
        while not self._stop_event.is_set():
            try:
                await self._connect_and_stream()
                delay = 1.0  # reset on clean disconnect
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 — reconnect-loop guard; disconnects are routine, logged
                logger.warning("ORBStream disconnected: %s — reconnecting in %.0fs", exc, delay)
                self._connected = False
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except TimeoutError:
                    pass
                delay = min(delay * 2, 30.0)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception as exc:  # noqa: BLE001 — best-effort close on shutdown
                logger.debug("ORBStream close on stop failed: %s", exc)

    async def _connect_and_stream(self) -> None:
        try:
            import websockets
        except ImportError as e:
            raise ImportError("websockets library required: pip install websockets") from e

        async with websockets.connect(self._ws_url, ping_interval=20, ping_timeout=10) as ws:
            self._ws = ws

            # Authenticate
            await ws.send(
                json.dumps(
                    {
                        "action": "auth",
                        "key": self._api_key,
                        "secret": self._api_secret,
                    }
                )
            )
            auth_resp = json.loads(await ws.recv())
            if isinstance(auth_resp, list):
                auth_resp = auth_resp[0]
            if auth_resp.get("T") != "success" and auth_resp.get("msg") != "authenticated":
                raise ValueError(f"IEX_AUTH_FAILED: {auth_resp}")

            # Subscribe to trades for all symbols
            await ws.send(
                json.dumps(
                    {
                        "action": "subscribe",
                        "trades": self._symbols,
                    }
                )
            )
            sub_resp = json.loads(await ws.recv())
            logger.info("ORBStream subscribed: %s symbols, resp=%s", len(self._symbols), sub_resp)

            # Trading statuses (halts / LULD pauses) go in a separate message so that a
            # feed that rejects the channel cannot take the trade subscription down with it.
            # The reply is handled asynchronously in _handle_messages.
            if self._on_status is not None:
                self._status_sub_pending = True
                await ws.send(json.dumps({"action": "subscribe", "statuses": self._symbols}))

            self._connected = True
            logger.info("ORBStream connected to IEX for %d symbols", len(self._symbols))

            async for raw in ws:
                if self._stop_event.is_set():
                    break
                await self._handle_messages(raw)

    async def _handle_messages(self, raw: str | bytes) -> None:
        try:
            messages = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            logger.debug("ORBStream: malformed message ignored: %s", exc)
            return
        if not isinstance(messages, list):
            messages = [messages]
        for msg in messages:
            try:
                t = msg.get("T", "")
                if t == "t":
                    await self._handle_trade(msg)
                elif t == "s":
                    await self._handle_status(msg)
                elif t in ("subscription", "error") and self._status_sub_pending:
                    self._handle_status_subscription_reply(msg)
                elif t == "error":
                    logger.warning("ORBStream server error: %s", msg)
                # bars ("b") not subscribed — trades only for real-time OR
            except Exception as exc:  # noqa: BLE001 — logged with traceback below (level varies)
                # a handler bug must be visible, but not once per trade message
                kind = type(exc).__name__
                log = logger.debug if kind in self._handler_error_types else logger.warning
                self._handler_error_types.add(kind)
                log("ORBStream: message handling error: %s — %s", exc, msg, exc_info=True)

    def _handle_status_subscription_reply(self, msg: dict[str, Any]) -> None:
        self._status_sub_pending = False
        if msg.get("T") == "subscription" and msg.get("statuses"):
            self.status_feed_available = True
            logger.info("ORBStream trading-status feed active for %d symbols",
                        len(msg.get("statuses") or []))
            return
        self.status_feed_available = False
        logger.warning(
            "halt_status_feed_unavailable resp=%s — halts detected only from broker rejections",
            msg,
        )

    async def _handle_status(self, msg: dict[str, Any]) -> None:
        symbol = msg.get("S", "")
        code = str(msg.get("sc", ""))
        if not symbol or not code or self._on_status is None:
            return
        try:
            await self._on_status(symbol, code)
        except Exception as exc:
            logger.error(
                "ORBStream: on_status callback error for %s: %s", symbol, exc, exc_info=True
            )

    async def _handle_trade(self, t: dict[str, Any]) -> None:
        symbol = t.get("S", "")
        if not symbol or symbol not in self._symbols:
            return
        try:
            price = Decimal(str(t["p"]))
            size = int(t["s"])
            ts_raw = t["t"]
            ts = (
                datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if isinstance(ts_raw, str)
                else ts_raw
            )
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
        except (KeyError, InvalidOperation, ValueError) as exc:
            logger.debug("ORBStream: bad trade for %s: %s", symbol, exc)
            return

        # --- Opening range accumulation ---
        if self._in_or_window(ts):
            acc = self._accum.setdefault(
                symbol,
                {
                    "or_open": price,
                    "or_high": price,
                    "or_low": price,
                    "or_close": price,
                    "or_volume": 0,
                    "trade_count": 0,
                    "first_ts": ts,
                },
            )
            acc["or_high"] = max(acc["or_high"], price)
            acc["or_low"] = min(acc["or_low"], price)
            acc["or_close"] = price
            acc["or_volume"] += size
            acc["trade_count"] += 1

            if self._on_range_update:
                snap = OROpeningRange(
                    symbol=symbol,
                    or_open=acc["or_open"],
                    or_high=acc["or_high"],
                    or_low=acc["or_low"],
                    or_close=acc["or_close"],
                    or_volume=acc["or_volume"],
                    observed_at=ts,
                    is_bullish=acc["or_close"] > acc["or_open"],
                    trade_count=acc["trade_count"],
                )
                try:
                    await self._on_range_update(symbol, snap)
                except Exception as exc:
                    logger.debug("ORBStream: range_update callback error: %s", exc, exc_info=True)
            return

        # --- Post-finalization breakout detection ---
        if symbol not in self._finalized or not self._armed.get(symbol, False):
            # Update prev_price even before finalization for crossing state
            self._prev_price[symbol] = price
            return

        or_range = self._finalized[symbol]
        if symbol in self._session_entries:
            # Already entered this symbol this session — no duplicate signal
            self._prev_price[symbol] = price
            return

        prev = self._prev_price.get(symbol)
        # Crossing: prev was at-or-below OR high AND current is above
        crossed = (prev is None or prev <= or_range.or_high) and price > or_range.or_high
        self._prev_price[symbol] = price

        if crossed:
            event = BreakoutEvent(
                symbol=symbol,
                trigger_price=price,
                trigger_time=ts,
                observed_at=datetime.now(UTC),
                or_high=or_range.or_high,
            )
            try:
                await self._on_breakout(event)
            except Exception as exc:
                logger.error(
                    "ORBStream: on_breakout callback error for %s: %s", symbol, exc, exc_info=True
                )

    def _in_or_window(self, ts: datetime) -> bool:
        t_et = ts.astimezone(ET).time()
        return _OR_START <= t_et < _OR_END

    def finalize_opening_range(
        self,
        symbol: str,
        rest_range: "OROpeningRange | None" = None,
    ) -> "OROpeningRange | None":
        """Freeze the opening range for symbol. Called at 09:35:30 ET.

        If rest_range is provided (from REST recovery), it overrides the
        accumulated stream data. Returns the finalized range, or None if
        no data was observed and no REST range provided.
        """
        if rest_range is not None:
            self._finalized[symbol] = rest_range
        elif symbol in self._accum:
            acc = self._accum[symbol]
            self._finalized[symbol] = OROpeningRange(
                symbol=symbol,
                or_open=acc["or_open"],
                or_high=acc["or_high"],
                or_low=acc["or_low"],
                or_close=acc["or_close"],
                or_volume=acc["or_volume"],
                observed_at=datetime.now(UTC),
                is_bullish=acc["or_close"] > acc["or_open"],
                trade_count=acc["trade_count"],
            )
        else:
            logger.warning("ORBStream: no opening range data for %s — symbol excluded", symbol)
            return None

        # Arm the crossing detector: treat current price as unknown (None)
        # so the first post-finalization trade above OR high fires a signal.
        self._armed[symbol] = True
        if symbol not in self._prev_price:
            self._prev_price[symbol] = None

        return self._finalized[symbol]

    async def replace_symbols(self, symbols: list[str], symbol_cap: int = 30) -> None:
        """Re-point the live subscription at `symbols` (full-universe selection at 09:35).

        Unsubscribes removed symbols BEFORE subscribing new ones so the server-side count
        never exceeds the IEX cap, and keeps one connection (the free plan allows one).
        If the socket is down the new list is used by the reconnect loop's subscribe.
        """
        if len(symbols) > symbol_cap:
            raise ValueError(f"SYMBOL_CAP_EXCEEDED: {len(symbols)} > {symbol_cap}")
        old = list(self._symbols)
        removed = [s for s in old if s not in symbols]
        added = [s for s in symbols if s not in old]
        self._symbols = list(symbols)
        ws = self._ws
        if ws is None or not self._connected or (not removed and not added):
            logger.info("ORBStream symbols replaced offline added=%d removed=%d", len(added),
                        len(removed))
            return
        with_status = self._on_status is not None and self.status_feed_available is True
        try:
            if removed:
                msg: dict[str, Any] = {"action": "unsubscribe", "trades": removed}
                if with_status:
                    msg["statuses"] = removed
                await ws.send(json.dumps(msg))
            if added:
                msg = {"action": "subscribe", "trades": added}
                if with_status:
                    msg["statuses"] = added
                await ws.send(json.dumps(msg))
        except Exception as exc:  # noqa: BLE001 — broken socket is routine; reconnect resubscribes
            # A failed send means the socket is broken; reconnect subscribes self._symbols.
            logger.warning("ORBStream replace_symbols send failed: %s — reconnect resubscribes",
                           exc)
            return
        logger.info("ORBStream symbols replaced live added=%s removed=%d total=%d",
                    added, len(removed), len(self._symbols))

    def mark_entry_accepted(self, symbol: str) -> None:
        """Call after broker accepts an entry order — prevents duplicate signals."""
        self._session_entries.add(symbol)

    def reset_session(self) -> None:
        """Clear all per-session state at end of day."""
        self._accum.clear()
        self._finalized.clear()
        self._prev_price.clear()
        self._armed.clear()
        self._session_entries.clear()

    def get_opening_range(self, symbol: str) -> "OROpeningRange | None":
        return self._finalized.get(symbol)

    def is_connected(self) -> bool:
        return self._connected

    def set_symbol_rank(self, symbol: str, rank: int) -> None:
        """Set RVOL rank on pending breakout events (called after candidate freeze)."""
        # Stored for use in future BreakoutEvent construction
        if not hasattr(self, "_ranks"):
            self._ranks: dict[str, int] = {}
        self._ranks[symbol] = rank


# ---------------------------------------------------------------------------
# REST recovery
# ---------------------------------------------------------------------------


def or_window_bars(bars: list[dict], session_date: date) -> list[dict]:  # type: ignore[type-arg]
    """Keep only 1-minute bars stamped 09:30:00–09:34:59 ET on session_date.

    The bars API treats `end` as inclusive, so a 09:30→09:35 query also returns the
    09:35 bar; including it would build a 6-minute range.
    """
    kept = []
    for b in bars:
        try:
            ts = datetime.fromisoformat(str(b["t"]).replace("Z", "+00:00")).astimezone(ET)
        except (KeyError, ValueError):
            continue
        if ts.date() == session_date and _OR_START <= ts.time() < _OR_END:
            kept.append(b)
    return kept


async def fetch_rest_opening_range(
    symbol: str,
    session_date: date,
    api_key: str,
    api_secret: str,
    feed: str = "iex",
) -> "OROpeningRange | None":
    """Fetch completed 09:30–09:35 1-minute bars via REST for a given symbol/session.

    Used as recovery when stream data is missing or the process started late.
    Returns None if no bars are available for the interval.
    """
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    start = datetime(session_date.year, session_date.month, session_date.day, 9, 30, 0, tzinfo=et)
    end = datetime(session_date.year, session_date.month, session_date.day, 9, 35, 0, tzinfo=et)

    headers = {
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": api_secret,
    }
    params: dict[str, str | int] = {
        "symbols": symbol,
        "timeframe": "1Min",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "feed": feed,
        "limit": 10,
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{DATA_REST}/v2/stocks/bars",
                headers=headers,
                params=params,
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPStatusError as exc:
        logger.warning("ORBStream REST recovery failed for %s: %s", symbol, exc)
        return None
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("ORBStream REST recovery error for %s: %s", symbol, exc)
        return None
    except Exception as exc:
        logger.warning("ORBStream REST recovery error for %s: %s", symbol, exc, exc_info=True)
        return None

    bars_map = data.get("bars", {})
    bars = or_window_bars(bars_map.get(symbol, []), session_date)
    if not bars:
        return None

    or_open = Decimal(str(bars[0]["o"]))
    or_high = max(Decimal(str(b["h"])) for b in bars)
    or_low = min(Decimal(str(b["l"])) for b in bars)
    or_close = Decimal(str(bars[-1]["c"]))
    or_volume = sum(int(b["v"]) for b in bars)

    return OROpeningRange(
        symbol=symbol,
        or_open=or_open,
        or_high=or_high,
        or_low=or_low,
        or_close=or_close,
        or_volume=or_volume,
        observed_at=datetime.now(UTC),
        is_bullish=or_close > or_open,
        trade_count=len(bars),  # bar count, not trade count
    )
