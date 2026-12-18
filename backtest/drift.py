"""Backtest-vs-live drift monitor: how faithfully does the engine reproduce a live session?

Each trading-day night (``ops/experiment-nightly.sh``, host side, before the experiments
step) the live paper session of date D is read from PostgreSQL (read-only) and replayed
through the backtest engine's live-entry path (``engine._run_day_production`` ->
``backtest/live_entry.py``, ``config.production()`` params) in BOTH ambiguity modes, on the
SAME frozen 09:35 candidate list live traded. The per-symbol and aggregate differences are
written as JSON to ``$BACKTEST_RUNS_DIR/drift/<D>.json`` (default
``~/.altoguarda/experiment-runner/drift/<D>.json``). Deterministic computation only: no
LLM, nothing runs in the api or worker pods, nothing places or cancels an order.

Live inputs (read-only transaction, ``ALTOGUARDA_DRIFT_DATABASE_URL``):

* ``orb_sessions`` — id, scope, frozen_at, session_stats (``spy_below_sma200`` and
  ``vix_stress`` are the regime flags live sized with that day).
* ``orb_opening_ranges`` — THE frozen candidate list (written once by
  ``orb_or_collection.finalize_candidates`` at 09:35:30): OR open/high/low/close, OR volume,
  ``liquidity_volume`` (what live sizes the 1 % liquidity cap on), RVOL, rank, is_bullish,
  ATR14, entry_limit, stop_reference. Replaying exactly this list isolates the entry and
  exit logic from universe differences (a known, separately tracked fidelity gap).
* ``orb_universe`` — prior_close per symbol (the relative-strength check) and
  ``source = 'etf_floor'`` (SPY/QQQ: market entry orders). SPY's prior close is the RS
  benchmark.
* ``orb_signals`` — every breakout trigger and its decision (ELIGIBLE or the rejection
  code, e.g. CANDLE_CLOSE_REJECTED, BEARISH_OR_DOJI).
* ``orb_positions`` + ``orb_commands`` — entries, fills, P&L, and the exit reason via
  ``app.orb_utilities.classify_exit`` over the position's sell command types (the same rule
  the worker's counters and TRADE_OUTCOME use).

Bars: 1-minute SIP bars for D (09:30-16:00 ET, ``adjustment=raw`` so prices are those
live saw) for the candidates + SPY, downloaded through the market-data-only client
(``alpaca_data.market_data_client``: only https://data.alpaca.markets is reachable) with
``ALPACA_KEY_ID`` / ``ALPACA_SECRET_KEY``, into ``DRIFT_DATA_DIR`` (default
``~/.altoguarda/drift_data``). That root is checked with ``forward_data.ensure_separate``
against both ``BACKTEST_DATA_DIR`` and ``FORWARD_DATA_DIR`` and never written inside either
(adding files under ``FORWARD_DATA_DIR`` would change the forward arms' data digest).
Append-only per day. No keys and bars missing -> status ``no_market_data`` (exit 0).

Equity: the replay sizes at the session's start equity, derived as the live paper account
equity now (api pod ``/api/v1/live/account``, the runner's account-scale source) minus the
realized P&L of every position of a session on or after D (same scope). That ignores
deposits / fees after D's open (paper: none in practice). ``--equity`` overrides; if
neither is available the production preset's 100 000 is used and the report says so
(``equity.source = "default"``) — P&L and quantities then do not compare, decisions do.

Definitions (per ambiguity mode; the top-level ``metrics`` are the conservative mode):

* entered — an entry ORDER was decided. Live: the symbol has an ``orb_positions`` row
  (any state, filled or not, e.g. a TTL-cancelled limit). Sim: the engine placed an order
  (it filled, or it was cancelled: TTL_EXPIRED / DAILY_LOSS_FLATTEN_CANCELLED).
* filled — live ``actual_quantity > 0``; sim produced a trade.
* decision universe U = live-entered U sim-entered U {symbols live rejected with a
  trigger} (any ``orb_signals`` row without a position).
* decision_parity = |{s in U : live entered(s) == sim entered(s)}| / |U| (None if U is
  empty: no trigger, no entry on either side).
* entry_match_rate = |filled live AND filled sim| / |filled live OR filled sim| (None if
  neither side filled anything).
* exit_reason_match_rate = over symbols filled on both sides, the share whose exit reason
  matches (stopped / eod / emergency / target_hit; sim STOP and BREAKEVEN -> stopped,
  EOD / EOD_DATA_GAP / DAILY_LOSS_FLATTEN -> eod). None if nothing filled on both sides.
* entry_time_delta_min = sim fill bar start - live ``filled_at`` (minutes; live stamps
  ``filled_at`` at submission, so this is decision-to-bar lag, within one bar).
  entry_price_delta_bps = (sim fill - live avg entry) / live avg entry * 1e4.
* pnl_live = sum of live ``realized_pnl_usd`` (gross: Alpaca paper charges no commission);
  pnl_sim_<mode> = sum of sim GROSS P&L (the engine's net P&L, with its commission model,
  is reported per mode as ``pnl_sim_net``); pnl_gap = pnl_sim_conservative - pnl_live
  (positive = the backtest is more optimistic than live).
* healthy = decision_parity >= 0.95 (conservative mode).

This module is not part of the engine digest closure (nothing in the engine imports it);
the report carries ``engine_digest`` over the bars digest so a report is reproducible.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
SCHEMA = "drift-report/v1"
DB_ENV = "ALTOGUARDA_DRIFT_DATABASE_URL"
SCOPE_ENV = "ALTOGUARDA_DRIFT_SCOPE"
DATA_ENV = "DRIFT_DATA_DIR"
MODES = ("conservative", "optimistic")
HEALTHY_PARITY = 0.95
DEFAULT_EQUITY = Decimal("100000")  # config.production().initial_equity
SESSION_DONE_ET = time(16, 15)      # a session is complete after the live hours
BARS_FEED = "sip"                   # backtest bars (live streams IEX: a known gap)
BARS_ADJUSTMENT = "raw"             # prices exactly as traded on D (live OR values are raw)

# exit reasons as app.orb_utilities.EXIT_REASON_BY_COMMAND names them
SIM_EXIT_REASON = {
    "STOP": "stopped", "BREAKEVEN": "stopped", "TARGET": "target_hit", "EOD": "eod",
    "EOD_DATA_GAP": "eod", "DAILY_LOSS_FLATTEN": "eod",
}
# sim rejections that mean an order had been placed (and was then cancelled)
SIM_ORDER_CANCELLED = ("TTL_EXPIRED", "DAILY_LOSS_FLATTEN_CANCELLED")


class DriftSkip(Exception):
    """Nothing to compare (no market data, no session, ...): a status, not a failure."""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


class DriftTimeout(Exception):
    """--max-minutes elapsed."""


# ---------------------------------------------------------------------------
# Live side: SQL (read-only) and parsing
# ---------------------------------------------------------------------------

SQL_SESSION_DATES = """
SELECT session, scope, created_at FROM orb_sessions
 WHERE session <= $1 AND frozen_at IS NOT NULL AND ($2::text IS NULL OR scope = $2)
 ORDER BY session DESC, created_at DESC LIMIT 20"""

SQL_SESSION = """
SELECT id, session, scope, strategy_version, feed, frozen_at, candidate_count,
       session_stats::text AS session_stats
  FROM orb_sessions
 WHERE session = $1 AND ($2::text IS NULL OR scope = $2)
 ORDER BY created_at DESC LIMIT 1"""

SQL_CANDIDATES = """
SELECT symbol, rvol_rank, rvol, or_open, or_high, or_low, or_close, or_volume,
       liquidity_volume, is_bullish, atr14, entry_limit, stop_reference, source, finalized_at
  FROM orb_opening_ranges WHERE session_id = $1
 ORDER BY rvol_rank NULLS LAST, symbol"""

SQL_UNIVERSE = """
SELECT symbol, prior_close, source FROM orb_universe WHERE session_id = $1 ORDER BY symbol"""

SQL_SIGNALS = """
SELECT id, symbol, signal_type, decision, rejection_reason, trigger_time, trigger_price,
       quantity
  FROM orb_signals WHERE session_id = $1 ORDER BY trigger_time, symbol"""

SQL_POSITIONS = """
SELECT p.id, p.symbol, p.state, p.signal_id, p.planned_quantity, p.planned_entry_price,
       p.actual_quantity, p.actual_avg_entry, p.actual_stop_price, p.realized_pnl_usd,
       p.submitted_at, p.filled_at, p.closed_at,
       COALESCE(array_remove(array_agg(DISTINCT c.command_type)
                FILTER (WHERE c.command_type IN ('STOP', 'EXIT', 'EMERGENCY_EXIT', 'TARGET')),
                NULL), '{}') AS sell_types
  FROM orb_positions p LEFT JOIN orb_commands c ON c.position_id = p.id
 WHERE p.session_id = $1
 GROUP BY p.id ORDER BY p.submitted_at NULLS LAST, p.symbol"""

# realized P&L of every position of a session on/after D in the scope (equity derivation)
SQL_PNL_SINCE = """
SELECT COALESCE(SUM(p.realized_pnl_usd), 0) AS pnl
  FROM orb_positions p JOIN orb_sessions s ON s.id = p.session_id
 WHERE s.session >= $1 AND s.scope = $2 AND p.realized_pnl_usd IS NOT NULL"""


def _dec(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _ts(v: Any) -> datetime | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def _iso(v: datetime | None) -> str | None:
    return v.astimezone(ZoneInfo("UTC")).isoformat() if v is not None else None


def _s(v: Decimal | None) -> str | None:
    return str(v) if v is not None else None


def _usd(v: Decimal | None) -> str | None:
    """Money for the report, to the cent (live numerics carry 25+ digits)."""
    return str(v.quantize(Decimal("0.01"))) if v is not None else None


@dataclass
class LiveCandidate:
    symbol: str
    rvol_rank: int
    rvol: Decimal
    or_open: Decimal
    or_high: Decimal
    or_low: Decimal
    or_close: Decimal
    or_volume: int
    liquidity_volume: int | None
    is_bullish: bool
    atr14: Decimal
    entry_limit: Decimal | None
    stop_reference: Decimal | None
    prior_close: Decimal | None
    is_etf_floor: bool


@dataclass
class LiveSignal:
    symbol: str
    decision: str
    rejection_reason: str | None
    trigger_time: datetime | None
    trigger_price: Decimal | None
    signal_id: str = ""


@dataclass
class LivePosition:
    symbol: str
    state: str
    quantity: int
    avg_entry: Decimal | None
    stop_price: Decimal | None
    realized_pnl: Decimal | None
    submitted_at: datetime | None
    filled_at: datetime | None
    closed_at: datetime | None
    sell_types: list[str] = field(default_factory=list)
    signal_id: str | None = None

    @property
    def filled(self) -> bool:
        return self.quantity > 0

    @property
    def exit_reason(self) -> str | None:
        """classify_exit over the sell command types (as orb_eod / orb_restore do)."""
        if not self.filled:
            return "no_fill" if self.state in ("CLOSED", "CANCELED", "REJECTED") else None
        if self.state != "CLOSED":
            return "open"
        from app.orb_utilities import classify_exit  # noqa: PLC0415 — pure function
        return classify_exit({t: 1 for t in self.sell_types})


@dataclass
class LiveSession:
    session_id: str
    session_date: date
    scope: str
    strategy_version: str
    feed: str
    frozen_at: datetime | None
    stats: dict[str, Any]
    candidates: list[LiveCandidate]
    signals: list[LiveSignal]
    positions: list[LivePosition]
    spy_prior_close: Decimal | None

    @property
    def spy_below_sma200(self) -> bool:
        return bool(self.stats.get("spy_below_sma200"))

    @property
    def vix_stress(self) -> bool:
        return bool(self.stats.get("vix_stress"))

    def summary(self) -> dict[str, Any]:
        """JSON view of what was read (the report's ``live`` block)."""
        return {
            "session_id": self.session_id, "date": self.session_date.isoformat(),
            "scope": self.scope, "strategy_version": self.strategy_version,
            "feed": self.feed, "frozen_at": _iso(self.frozen_at),
            "spy_below_sma200": self.spy_below_sma200, "vix_stress": self.vix_stress,
            "spy_prior_close": _s(self.spy_prior_close),
            "candidates": [{
                "symbol": c.symbol, "rvol_rank": c.rvol_rank, "rvol": str(c.rvol),
                "or_open": str(c.or_open), "or_high": str(c.or_high),
                "or_low": str(c.or_low), "or_close": str(c.or_close),
                "or_volume": c.or_volume, "liquidity_volume": c.liquidity_volume,
                "is_bullish": c.is_bullish, "atr14": str(c.atr14),
                "entry_limit": _s(c.entry_limit), "stop_reference": _s(c.stop_reference),
                "prior_close": _s(c.prior_close), "is_etf_floor": c.is_etf_floor,
            } for c in self.candidates],
            "signals": [{
                "symbol": s.symbol, "decision": s.decision,
                "rejection_reason": s.rejection_reason,
                "trigger_time": _iso(s.trigger_time), "trigger_price": _s(s.trigger_price),
            } for s in self.signals],
            "positions": [{
                "symbol": p.symbol, "state": p.state, "quantity": p.quantity,
                "avg_entry": _s(p.avg_entry), "stop_price": _s(p.stop_price),
                "realized_pnl": _usd(p.realized_pnl), "submitted_at": _iso(p.submitted_at),
                "filled_at": _iso(p.filled_at), "closed_at": _iso(p.closed_at),
                "sell_types": sorted(p.sell_types), "exit_reason": p.exit_reason,
            } for p in self.positions],
        }


def parse_live_session(
    session_row: Mapping[str, Any],
    candidate_rows: Iterable[Mapping[str, Any]],
    universe_rows: Iterable[Mapping[str, Any]],
    signal_rows: Iterable[Mapping[str, Any]],
    position_rows: Iterable[Mapping[str, Any]],
) -> LiveSession:
    """Rows (asyncpg Records or dicts) -> LiveSession. Pure."""
    stats_raw = session_row.get("session_stats")
    stats: dict[str, Any] = {}
    if isinstance(stats_raw, str) and stats_raw:
        stats = json.loads(stats_raw)
    elif isinstance(stats_raw, Mapping):
        stats = dict(stats_raw)
    universe = {str(u["symbol"]): u for u in universe_rows}
    cands: list[LiveCandidate] = []
    for i, r in enumerate(candidate_rows):
        sym = str(r["symbol"])
        u = universe.get(sym, {})
        cands.append(LiveCandidate(
            symbol=sym, rvol_rank=int(r.get("rvol_rank") or (i + 1)),
            rvol=_dec(r["rvol"]) or Decimal(0),
            or_open=_dec(r["or_open"]) or Decimal(0), or_high=_dec(r["or_high"]) or Decimal(0),
            or_low=_dec(r["or_low"]) or Decimal(0), or_close=_dec(r["or_close"]) or Decimal(0),
            or_volume=int(r.get("or_volume") or 0),
            liquidity_volume=(int(r["liquidity_volume"])
                              if r.get("liquidity_volume") is not None else None),
            is_bullish=bool(r["is_bullish"]), atr14=_dec(r["atr14"]) or Decimal(0),
            entry_limit=_dec(r.get("entry_limit")), stop_reference=_dec(r.get("stop_reference")),
            prior_close=_dec(u.get("prior_close")),
            is_etf_floor=str(u.get("source") or "") == "etf_floor",
        ))
    spy = universe.get("SPY")
    signals = [LiveSignal(
        symbol=str(s["symbol"]), decision=str(s["decision"]),
        rejection_reason=s.get("rejection_reason"), trigger_time=_ts(s.get("trigger_time")),
        trigger_price=_dec(s.get("trigger_price")), signal_id=str(s.get("id") or ""),
    ) for s in signal_rows]
    positions = [LivePosition(
        symbol=str(p["symbol"]), state=str(p["state"]),
        quantity=int(p.get("actual_quantity") or 0),
        avg_entry=_dec(p.get("actual_avg_entry")), stop_price=_dec(p.get("actual_stop_price")),
        realized_pnl=_dec(p.get("realized_pnl_usd")), submitted_at=_ts(p.get("submitted_at")),
        filled_at=_ts(p.get("filled_at")), closed_at=_ts(p.get("closed_at")),
        sell_types=[str(t) for t in (p.get("sell_types") or [])],
        signal_id=p.get("signal_id"),
    ) for p in position_rows]
    sd = session_row["session"]
    return LiveSession(
        session_id=str(session_row["id"]),
        session_date=sd if isinstance(sd, date) else date.fromisoformat(str(sd)[:10]),
        scope=str(session_row.get("scope") or ""),
        strategy_version=str(session_row.get("strategy_version") or ""),
        feed=str(session_row.get("feed") or ""), frozen_at=_ts(session_row.get("frozen_at")),
        stats=stats, candidates=cands, signals=signals, positions=positions,
        spy_prior_close=_dec(spy.get("prior_close")) if spy is not None else None,
    )


def pick_latest_completed(dates: Sequence[date], now: datetime) -> date | None:
    """Most recent session date whose live hours are over at ``now``. Pure."""
    et = now.astimezone(ET)
    for d in sorted(set(dates), reverse=True):
        if d < et.date() or (d == et.date() and et.time() >= SESSION_DONE_ET):
            return d
    return None


def _asyncpg_dsn(dsn: str) -> str:
    return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)


async def _fetch_live(dsn: str, d: date | None, scope: str | None,
                      now: datetime) -> tuple[LiveSession | None, Decimal]:
    import asyncpg  # noqa: PLC0415

    conn = await asyncpg.connect(_asyncpg_dsn(dsn), timeout=15, server_settings={
        "default_transaction_read_only": "on", "statement_timeout": "60000",
        "application_name": "alt-backtest-drift"})
    try:
        async with conn.transaction(readonly=True):
            if d is None:
                rows = await conn.fetch(SQL_SESSION_DATES, now.astimezone(ET).date(), scope)
                d = pick_latest_completed([r["session"] for r in rows], now)
                if d is None:
                    return None, Decimal(0)
            srow = await conn.fetchrow(SQL_SESSION, d, scope)
            if srow is None:
                return None, Decimal(0)
            sid = srow["id"]
            live = parse_live_session(
                dict(srow), [dict(r) for r in await conn.fetch(SQL_CANDIDATES, sid)],
                [dict(r) for r in await conn.fetch(SQL_UNIVERSE, sid)],
                [dict(r) for r in await conn.fetch(SQL_SIGNALS, sid)],
                [dict(r) for r in await conn.fetch(SQL_POSITIONS, sid)])
            pnl = await conn.fetchval(SQL_PNL_SINCE, d, srow["scope"])
            return live, Decimal(str(pnl or 0))
    finally:
        await conn.close()


def load_live_session(dsn: str, d: date | None, scope: str | None,
                      now: datetime) -> tuple[LiveSession | None, Decimal]:
    """(session of D — or the latest completed one —, realized P&L of sessions >= D)."""
    return asyncio.run(_fetch_live(dsn, d, scope, now))


# ---------------------------------------------------------------------------
# Bars (market data only, own cache root — never backtest_data/ or FORWARD_DATA_DIR)
# ---------------------------------------------------------------------------


def default_data_root() -> Path:
    raw = os.environ.get(DATA_ENV, "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".altoguarda" / "drift_data"


def check_data_root(root: Path) -> None:
    """Refuse a drift bar root that overlaps the research cache or the forward cache."""
    from backtest.forward_data import default_forward_dir, ensure_separate  # noqa: PLC0415

    research = os.environ.get("BACKTEST_DATA_DIR", "").strip()
    repo_cache = Path(__file__).resolve().parents[1] / "backtest_data"
    for other in ([Path(research)] if research else []) + [repo_cache, default_forward_dir()]:
        ensure_separate(root, other)


def default_client_factory() -> Any | None:
    """Market-data-only Alpaca client, or None without ALPACA_KEY_ID / ALPACA_SECRET_KEY."""
    if not (os.environ.get("ALPACA_KEY_ID", "").strip()
            and os.environ.get("ALPACA_SECRET_KEY", "").strip()):
        return None
    from backtest.alpaca_data import market_data_client  # noqa: PLC0415
    from backtest.forward_data import MarketDataOnly  # noqa: PLC0415
    return MarketDataOnly(market_data_client())


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ensure_minute_bars(
    d: date, symbols: Sequence[str], *, root: Path,
    client_factory: Callable[[], Any | None] = default_client_factory,
) -> tuple[list[dict[str, Any]], str | None]:
    """1-minute bars of D for ``symbols`` (+ cached rows), and the day file's sha256.

    Only symbols never requested for D are fetched; rows are merged into
    ``root/minute/<year>/<D>.parquet`` and the manifest records every requested symbol (so
    a symbol without bars is not re-fetched nightly). Raises DriftSkip("no_market_data")
    when bars are needed and no market-data credentials are configured.
    """
    import pandas as pd  # noqa: PLC0415

    from backtest.cache import Manifest, read_parquet, write_parquet  # noqa: PLC0415

    check_data_root(root)
    path = root / "minute" / str(d.year) / f"{d.isoformat()}.parquet"
    manifest = Manifest(root / "manifest.json")
    entry = manifest._data.get("minute", {}).get(d.isoformat(), {})  # noqa: SLF001
    requested = set(entry.get("requested", [])) if path.exists() else set()
    need = sorted(set(symbols) - requested)
    if need:
        client = client_factory()
        if client is None:
            raise DriftSkip("no_market_data",
                            f"minute bars for {d} missing for {len(need)} symbol(s) and "
                            "ALPACA_KEY_ID / ALPACA_SECRET_KEY are not set")
        from backtest.download import BARS_BATCH, get_bars_resilient  # noqa: PLC0415
        start = datetime.combine(d, time(9, 30), tzinfo=ET).isoformat()
        end = datetime.combine(d, time(16, 0), tzinfo=ET).isoformat()
        rows: list[dict[str, Any]] = []
        counter = [0]
        for i in range(0, len(need), BARS_BATCH):
            got = get_bars_resilient(client, need[i:i + BARS_BATCH], counter, start=start,
                                     end=end, timeframe="1Min", feed=BARS_FEED,
                                     adjustment=BARS_ADJUSTMENT, limit=10000)
            for sym, sym_bars in got.items():
                for b in sym_bars:
                    rows.append({
                        "symbol": sym, "ts": b["t"], "open": str(b.get("o", "")),
                        "high": str(b.get("h", "")), "low": str(b.get("l", "")),
                        "close": str(b.get("c", "")), "volume": int(b.get("v", 0) or 0),
                    })
        old = read_parquet(path) if path.exists() else None
        if rows or old is not None:
            df = pd.DataFrame(rows, columns=["symbol", "ts", "open", "high", "low", "close",
                                             "volume"])
            if old is not None:
                df = pd.concat([old, df], ignore_index=True)
            df = df.drop_duplicates(subset=["symbol", "ts"], keep="last")
            write_parquet(df.sort_values(["symbol", "ts"], kind="stable"), path)
        manifest.mark_complete("minute", d.isoformat(), requests=counter[0], extra={
            "requested": sorted(requested | set(need)), "feed": BARS_FEED,
            "adjustment": BARS_ADJUSTMENT})
    if not path.exists():
        return [], None
    from backtest.live_entry import parse_ts  # noqa: PLC0415
    df = read_parquet(path)
    want = set(symbols)
    bars = [{
        "ts": parse_ts(r["ts"]).astimezone(ZoneInfo("UTC")).isoformat(),
        "open": Decimal(str(r["open"])), "high": Decimal(str(r["high"])),
        "low": Decimal(str(r["low"])), "close": Decimal(str(r["close"])),
        "volume": int(r.get("volume", 0) or 0), "symbol": str(r["symbol"]),
    } for _, r in df.iterrows() if str(r["symbol"]) in want]
    bars.sort(key=lambda b: (b["ts"], b["symbol"]))
    return bars, _file_sha256(path)


# ---------------------------------------------------------------------------
# Sim side: replay through the engine's live-entry path
# ---------------------------------------------------------------------------


@dataclass
class SimSymbol:
    entered: bool = False
    filled: bool = False
    quantity: int = 0
    signal_time: datetime | None = None
    entry_time: datetime | None = None
    entry_price: Decimal | None = None
    exit_time: datetime | None = None
    exit_reason: str | None = None
    pnl_gross: Decimal | None = None
    pnl_net: Decimal | None = None
    rejections: list[str] = field(default_factory=list)


def sim_from_engine_output(trades: Sequence[Any],
                           rejections: Sequence[tuple[str, str, str]]) -> dict[str, SimSymbol]:
    """Engine TradeRecords + (symbol, ts, reason) rejections -> per-symbol outcome. Pure."""
    out: dict[str, SimSymbol] = {}
    for sym, _ts_, reason in rejections:
        s = out.setdefault(sym, SimSymbol())
        s.rejections.append(reason)
        if reason in SIM_ORDER_CANCELLED:
            s.entered = True
    for t in trades:
        s = out.setdefault(t.symbol, SimSymbol())
        s.entered = s.filled = True
        s.quantity = int(t.qty)
        s.signal_time = _ts(t.signal_time)
        s.entry_time = _ts(t.entry_time)
        s.entry_price = Decimal(str(t.entry_price))
        s.exit_time = _ts(t.exit_time)
        s.exit_reason = SIM_EXIT_REASON.get(str(t.exit_reason), str(t.exit_reason).lower())
        s.pnl_gross = Decimal(str(t.gross_pnl))
        s.pnl_net = Decimal(str(t.net_pnl))
    return out


def engine_candidates(live: LiveSession) -> list[Any]:
    """The frozen live list as engine Candidates, in live rank order."""
    from backtest.universe import Candidate  # noqa: PLC0415
    out = []
    for c in sorted(live.candidates, key=lambda c: (c.rvol_rank, c.symbol)):
        out.append(Candidate(
            symbol=c.symbol, side="long", rvol=c.rvol, rvol_rank=c.rvol_rank, atr14=c.atr14,
            or_open=c.or_open, or_high=c.or_high, or_low=c.or_low, or_close=c.or_close,
            # live sizes the liquidity cap on the estimated full-market OR volume
            # (orb_entry: candidate.get("liquidity_volume") or candidate["or_volume"])
            or_volume=c.liquidity_volume or c.or_volume,
            prior_close=c.prior_close,  # type: ignore[arg-type]  # None -> RS fails open
            is_bullish=c.is_bullish, is_etf_floor=c.is_etf_floor,
        ))
    return out


def replay_config(d: date, mode: str, equity: Decimal) -> Any:
    from backtest.config import production  # noqa: PLC0415
    cfg = production(name=f"drift-{d.isoformat()}-{mode}", start=d, end=d)
    params = dataclasses.replace(cfg.params, ambiguity_mode=mode)
    return dataclasses.replace(cfg, params=params, initial_equity=equity, compounding=False)


def replay(live: LiveSession, bars: list[dict[str, Any]], mode: str,
           equity: Decimal) -> tuple[dict[str, SimSymbol], dict[str, Any]]:
    """Run D through ``engine._run_day_production`` on the frozen live candidates."""
    from backtest.engine import _run_day_production  # noqa: PLC0415

    cfg = replay_config(live.session_date, mode, equity)
    rejections: list[tuple[str, str, str]] = []
    trades, counters, n_missing = _run_day_production(
        config=cfg, d=live.session_date, candidates=engine_candidates(live), all_bars=bars,
        equity_start=equity, bear_regime=live.spy_below_sma200,
        vix_stress_flag=live.vix_stress, spy_prior_close=live.spy_prior_close,
        reject=lambda s, t, r: rejections.append((s, t, r)),
    )
    diag = dict(vars(counters))
    diag["missing_bar_candidates"] = n_missing
    return sim_from_engine_output(trades, rejections), diag


def input_mismatches(live: LiveSession) -> list[dict[str, Any]]:
    """Candidates whose stored entry_limit / stop differ from what the engine derives."""
    from app.research.alt_orb import entry_limit_price, stop_at_or_low  # noqa: PLC0415
    out = []
    for c in live.candidates:
        try:
            lim: Decimal | None = entry_limit_price(c.or_high, c.atr14)
        except ValueError:
            lim = None
        stop = stop_at_or_low(c.or_low)
        if (c.entry_limit is not None and lim != c.entry_limit) or (
                c.stop_reference is not None and stop != c.stop_reference):
            out.append({"symbol": c.symbol, "live_entry_limit": _s(c.entry_limit),
                        "sim_entry_limit": _s(lim), "live_stop": _s(c.stop_reference),
                        "sim_stop": _s(stop)})
    return out


# ---------------------------------------------------------------------------
# Diff and aggregation (pure)
# ---------------------------------------------------------------------------


@dataclass
class LiveSymbol:
    signaled: bool = False
    decisions: list[str] = field(default_factory=list)
    entered: bool = False
    filled: bool = False
    quantity: int = 0
    first_trigger: datetime | None = None
    entry_time: datetime | None = None
    entry_price: Decimal | None = None
    exit_time: datetime | None = None
    exit_reason: str | None = None
    pnl: Decimal | None = None


def live_by_symbol(live: LiveSession) -> dict[str, LiveSymbol]:
    out: dict[str, LiveSymbol] = {}
    for s in live.signals:
        ls = out.setdefault(s.symbol, LiveSymbol())
        ls.signaled = True
        if s.decision not in ls.decisions:
            ls.decisions.append(s.decision)
        if s.trigger_time is not None and (ls.first_trigger is None
                                           or s.trigger_time < ls.first_trigger):
            ls.first_trigger = s.trigger_time
    for p in live.positions:
        ls = out.setdefault(p.symbol, LiveSymbol())
        ls.entered = True
        if p.filled:
            ls.filled = True
            ls.quantity += p.quantity
            ls.entry_time = p.filled_at
            ls.entry_price = p.avg_entry
            ls.exit_time = p.closed_at
            ls.exit_reason = p.exit_reason
            ls.pnl = (ls.pnl or Decimal(0)) + (p.realized_pnl or Decimal(0))
        elif ls.exit_reason is None:
            ls.exit_reason = p.exit_reason
    return out


def _minutes(a: datetime | None, b: datetime | None) -> float | None:
    if a is None or b is None:
        return None
    return round((a - b).total_seconds() / 60.0, 2)


def _side(live_v: bool, sim_v: bool) -> str:
    return {(True, True): "both", (True, False): "live_only",
            (False, True): "sim_only", (False, False): "neither"}[(live_v, sim_v)]


def diff_symbol(ls: LiveSymbol, ss: SimSymbol) -> dict[str, Any]:
    """One symbol, one mode. Pure."""
    both_filled = ls.filled and ss.filled
    bps = None
    if both_filled and ls.entry_price and ss.entry_price is not None:
        bps = round(float((ss.entry_price - ls.entry_price) / ls.entry_price * 10000), 2)
    pnl_delta = None
    if both_filled and ls.pnl is not None and ss.pnl_gross is not None:
        pnl_delta = _usd(ss.pnl_gross - ls.pnl)
    return {
        "entry": _side(ls.entered, ss.entered),
        "fill": _side(ls.filled, ss.filled),
        "decision_match": ls.entered == ss.entered,
        "sim_entered": ss.entered, "sim_filled": ss.filled, "sim_quantity": ss.quantity,
        "sim_signal_time": _iso(ss.signal_time), "sim_entry_time": _iso(ss.entry_time),
        "sim_entry_price": _s(ss.entry_price), "sim_exit_time": _iso(ss.exit_time),
        "sim_exit_reason": ss.exit_reason, "sim_pnl_gross": _usd(ss.pnl_gross),
        "sim_pnl_net": _usd(ss.pnl_net), "sim_rejections": sorted(set(ss.rejections)),
        "entry_time_delta_min": _minutes(ss.entry_time, ls.entry_time) if both_filled else None,
        "entry_price_delta_bps": bps,
        "exit_reason_match": (ls.exit_reason == ss.exit_reason) if both_filled else None,
        "pnl_delta": pnl_delta,
    }


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def aggregate(live: Mapping[str, LiveSymbol], sim: Mapping[str, SimSymbol]) -> dict[str, Any]:
    """Aggregate metrics for one mode (definitions: module docstring). Pure."""
    syms = set(live) | set(sim)
    blank_l, blank_s = LiveSymbol(), SimSymbol()

    def L(s: str) -> LiveSymbol:  # noqa: N802
        return live.get(s, blank_l)

    def S(s: str) -> SimSymbol:  # noqa: N802
        return sim.get(s, blank_s)

    universe = sorted(s for s in syms if L(s).entered or S(s).entered or L(s).signaled)
    matches = [s for s in universe if L(s).entered == S(s).entered]
    filled_l = {s for s in syms if L(s).filled}
    filled_s = {s for s in syms if S(s).filled}
    both = sorted(filled_l & filled_s)
    exit_ok = [s for s in both if L(s).exit_reason == S(s).exit_reason]
    pnl_live = sum((L(s).pnl or Decimal(0) for s in filled_l), Decimal(0))
    pnl_sim = sum((S(s).pnl_gross or Decimal(0) for s in filled_s), Decimal(0))
    pnl_net = sum((S(s).pnl_net or Decimal(0) for s in filled_s), Decimal(0))
    deltas_t = [d for s in both if (d := _minutes(S(s).entry_time, L(s).entry_time))
                is not None]
    deltas_p = [float((S(s).entry_price - L(s).entry_price) / L(s).entry_price * 10000)  # type: ignore[operator]
                for s in both if S(s).entry_price is not None and L(s).entry_price]
    parity = _rate(len(matches), len(universe))
    return {
        "decision_universe": universe,
        "decision_matches": len(matches),
        "decision_parity": parity,
        "entered_live": sorted(s for s in syms if L(s).entered),
        "entered_sim": sorted(s for s in syms if S(s).entered),
        "entered_both": sorted(s for s in syms if L(s).entered and S(s).entered),
        "entered_live_only": sorted(s for s in syms if L(s).entered and not S(s).entered),
        "entered_sim_only": sorted(s for s in syms if S(s).entered and not L(s).entered),
        "filled_live": sorted(filled_l), "filled_sim": sorted(filled_s), "filled_both": both,
        "entry_match_rate": _rate(len(both), len(filled_l | filled_s)),
        "exit_reason_match_rate": _rate(len(exit_ok), len(both)),
        "mean_abs_entry_time_delta_min": (round(sum(abs(x) for x in deltas_t) / len(deltas_t), 2)
                                          if deltas_t else None),
        "mean_abs_entry_price_delta_bps": (round(sum(abs(x) for x in deltas_p) / len(deltas_p), 2)
                                           if deltas_p else None),
        "pnl_live": _usd(pnl_live), "pnl_sim": _usd(pnl_sim), "pnl_sim_net": _usd(pnl_net),
        "pnl_gap": _usd(pnl_sim - pnl_live),
        "healthy": None if parity is None else parity >= HEALTHY_PARITY,
    }


def build_comparison(live: LiveSession,
                     sim_by_mode: Mapping[str, Mapping[str, SimSymbol]]) -> dict[str, Any]:
    """Per-symbol rows + per-mode aggregates + top-level metrics. Pure."""
    lb = live_by_symbol(live)
    ranks = {c.symbol: c.rvol_rank for c in live.candidates}
    syms = set(lb) | set(ranks)
    for sim in sim_by_mode.values():
        syms |= set(sim)
    rows = []
    for sym in sorted(syms, key=lambda s: (ranks.get(s, 10**6), s)):
        ls = lb.get(sym, LiveSymbol())
        rows.append({
            "symbol": sym, "rvol_rank": ranks.get(sym),
            "live": {
                "signaled": ls.signaled, "decisions": ls.decisions, "entered": ls.entered,
                "filled": ls.filled, "quantity": ls.quantity,
                "first_trigger": _iso(ls.first_trigger), "entry_time": _iso(ls.entry_time),
                "entry_price": _s(ls.entry_price), "exit_time": _iso(ls.exit_time),
                "exit_reason": ls.exit_reason, "pnl": _usd(ls.pnl),
            },
            "sim": {m: diff_symbol(ls, sim.get(sym, SimSymbol()))
                    for m, sim in sim_by_mode.items()},
        })
    modes = {m: aggregate(lb, sim) for m, sim in sim_by_mode.items()}
    cons = modes.get("conservative") or next(iter(modes.values()), {})
    metrics: dict[str, Any] = {
        "decision_parity": cons.get("decision_parity"),
        "entry_match_rate": cons.get("entry_match_rate"),
        "exit_reason_match_rate": cons.get("exit_reason_match_rate"),
        "pnl_live": cons.get("pnl_live", _usd(sum(
            (ls.pnl or Decimal(0) for ls in lb.values() if ls.filled), Decimal(0)))),
        "healthy": cons.get("healthy"), "healthy_threshold": HEALTHY_PARITY,
    }
    for m in MODES:
        if m in modes:
            metrics[f"pnl_sim_{m}"] = modes[m]["pnl_sim"]
    metrics["pnl_gap"] = cons.get("pnl_gap")
    return {"metrics": metrics, "modes": modes, "symbols": rows}


# ---------------------------------------------------------------------------
# Skip-lever counterfactuals (alt-agi lever registry)
# ---------------------------------------------------------------------------
#
# The replay simulates every frozen candidate with the engine, which knows nothing about
# alt-agi's skip levers. For a symbol live REFUSED with CATALYST_VETO:* or
# ELIGIBILITY_EXCLUDED:* (and never entered), the simulated outcome is the counterfactual
# of that veto. Symbols excluded before the 09:35 freeze have no opening range and are not
# replayable (they are not in the frozen list).

SKIP_LEVER_PREFIXES = {"CATALYST_VETO": "catalyst_veto",
                       "ELIGIBILITY_EXCLUDED": "eligibility_exclusion"}


def _float_or_none(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def skip_replay_items(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """[{symbol, lever_id, decision, sim_filled, sim_quantity, sim_pnl_gross,
    sim_pnl_optimistic}] for vetoed, never-entered symbols. Pure."""
    items: list[dict[str, Any]] = []
    for row in report.get("symbols") or []:
        live = row.get("live") or {}
        if live.get("entered"):
            continue
        decision = next((d for d in live.get("decisions") or []
                         if any(str(d).startswith(p) for p in SKIP_LEVER_PREFIXES)), None)
        if decision is None:
            continue
        lever = next(lv for p, lv in SKIP_LEVER_PREFIXES.items() if str(decision).startswith(p))
        sim = row.get("sim") or {}
        cons, opt = sim.get("conservative") or {}, sim.get("optimistic") or {}
        items.append({
            "symbol": str(row["symbol"]), "lever_id": lever, "decision": str(decision)[:200],
            "sim_filled": bool(cons.get("sim_filled")),
            "sim_quantity": int(cons.get("sim_quantity") or 0),
            "sim_pnl_gross": _float_or_none(cons.get("sim_pnl_gross")),
            "sim_pnl_optimistic": _float_or_none(opt.get("sim_pnl_gross")),
        })
    return items


def post_skip_replays(report: Mapping[str, Any]) -> str:
    """POST the report's skip-lever counterfactuals to alt-agi (runner token). Best
    effort: returns an outcome label, never raises."""
    token = os.environ.get("ALT_AGI_EXPERIMENT_RUNNER_TOKEN", "")
    url = os.environ.get("ALT_AGI_API_URL", "")
    if not token or not url:
        return "skipped: no ALT_AGI_EXPERIMENT_RUNNER_TOKEN / ALT_AGI_API_URL"
    items = report.get("skip_replay", {}).get("items") or []
    try:
        from backtest.experiment_runner import AltAgiClient  # noqa: PLC0415
        client = AltAgiClient(url, token)
        try:
            client.post_skip_replays(str(report["date"]), items,
                                     engine_ref=report.get("engine_ref"),
                                     engine_digest=report.get("engine_digest"))
        finally:
            client.close()
        return f"posted {len(items)} item(s)"
    except Exception as exc:  # noqa: BLE001 — the drift report itself is unaffected
        return f"failed: {type(exc).__name__}"


# ---------------------------------------------------------------------------
# Equity, output, orchestration
# ---------------------------------------------------------------------------


def resolve_equity(explicit: Decimal | None,
                   live_equity: Callable[[], tuple[Decimal, str]] | None,
                   pnl_since: Decimal) -> tuple[Decimal, str, str]:
    """(equity, source, note): --equity, else live equity now - P&L since D, else default."""
    if explicit is not None:
        return explicit, "explicit", f"--equity {explicit}"
    if live_equity is not None:
        try:
            eq, as_of = live_equity()
            start = (eq - pnl_since).quantize(Decimal("0.01"))
            return start, "derived", (f"live account equity {eq} (as_of {as_of}) minus "
                                      f"realized P&L {_usd(pnl_since)} of sessions on/after D")
        except Exception as exc:  # noqa: BLE001 — any failure: documented default
            logger.warning("drift: live equity unavailable (%s); using the default", exc)
            return DEFAULT_EQUITY, "default", f"live equity unavailable: {exc}"
    return DEFAULT_EQUITY, "default", "no equity source configured"


def default_out_dir() -> Path:
    runs = os.environ.get("BACKTEST_RUNS_DIR", "").strip()
    if runs:
        return Path(runs).expanduser() / "drift"
    state = os.environ.get("EXPERIMENT_STATE_DIR", "").strip()
    base = Path(state).expanduser() if state else Path.home() / ".altoguarda" / "experiment-runner"
    return base / "drift"


def write_report(path: Path, report: Mapping[str, Any]) -> Path:
    """Atomic JSON write (temp file in the same directory, then os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, sort_keys=True, default=str)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def _digest_json(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def compute_report(live: LiveSession, *, equity: tuple[Decimal, str, str],
                   bars_fn: Callable[[date, list[str]], tuple[list[dict[str, Any]], str | None]],
                   replay_fn: Callable[..., tuple[dict[str, SimSymbol], dict[str, Any]]] = replay,
                   engine_digest_fn: Callable[[str | None], str] | None = None,
                   now: datetime | None = None) -> dict[str, Any]:
    """Live session -> drift report (status ok / no_market_data / no_candidates)."""
    now = now or datetime.now(ZoneInfo("UTC"))
    live_view = live.summary()
    eq, eq_source, eq_note = equity
    report: dict[str, Any] = {
        "schema": SCHEMA, "date": live.session_date.isoformat(), "label": "BAR_MODELED",
        "generated_at": now.astimezone(ZoneInfo("UTC")).isoformat(),
        "equity": {"value": str(eq), "source": eq_source, "note": eq_note},
        "inputs": {"live_digest": _digest_json(live_view), "bars_feed": BARS_FEED,
                   "bars_adjustment": BARS_ADJUSTMENT, "universe": "live frozen 09:35 list"},
        "live": live_view,
    }
    if not live.candidates:
        report["status"] = "no_candidates"
        report.update(build_comparison(live, {}))
        return report
    symbols = sorted({c.symbol for c in live.candidates} | {"SPY"})
    try:
        bars, data_digest = bars_fn(live.session_date, symbols)
    except DriftSkip as skip:
        report["status"] = skip.status
        report["notes"] = [str(skip)]
        report.update(build_comparison(live, {}))
        return report
    with_bars = {b["symbol"] for b in bars}
    report["inputs"]["data_digest"] = data_digest
    report["inputs"]["symbols_without_bars"] = sorted(set(symbols) - with_bars)
    if engine_digest_fn is None:
        from backtest.engine_digest import engine_digest  # noqa: PLC0415
        engine_digest_fn = engine_digest
    report["engine_digest"] = engine_digest_fn(data_digest)
    sim_by_mode: dict[str, dict[str, SimSymbol]] = {}
    diagnostics: dict[str, Any] = {}
    for mode in MODES:
        sim_by_mode[mode], diagnostics[mode] = replay_fn(live, bars, mode, eq)
    report.update(build_comparison(live, sim_by_mode))
    for mode in MODES:
        report["modes"][mode]["entry_diagnostics"] = diagnostics[mode]
    try:
        report["input_mismatches"] = input_mismatches(live)
    except Exception as exc:  # noqa: BLE001 — diagnostic only
        report["input_mismatches"] = [{"error": str(exc)}]
    report["skip_replay"] = {"mode": "conservative (sim_pnl_optimistic: optimistic)",
                             "items": skip_replay_items(report)}
    report["status"] = "ok"
    return report


def _engine_ref() -> str | None:
    import subprocess  # noqa: PLC0415
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parents[1],
                              capture_output=True, text=True, timeout=10,
                              check=True).stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def refuse_quiet_hours(now: datetime, is_trading_day: Callable[[date], bool] | None = None
                       ) -> bool:
    """True (refuse) during 07:30-16:15 ET on a NYSE trading day."""
    from backtest.experiment_runner import in_quiet_hours  # noqa: PLC0415
    return in_quiet_hours(now, is_trading_day) if is_trading_day else in_quiet_hours(now)


def run(*, d: date | None, out: Path | None, equity: Decimal | None = None,
        scope: str | None = None, max_minutes: float | None = 20.0,
        now: datetime | None = None, is_trading_day: Callable[[date], bool] | None = None,
        load_fn: Callable[..., tuple[LiveSession | None, Decimal]] | None = None,
        bars_fn: Callable[[date, list[str]], tuple[list[dict[str, Any]], str | None]] | None = None,
        live_equity_fn: Callable[[], tuple[Decimal, str]] | None = None,
        replay_fn: Callable[..., tuple[dict[str, SimSymbol], dict[str, Any]]] = replay,
        engine_digest_fn: Callable[[str | None], str] | None = None) -> int:
    """CLI body. 0 = report written or a documented skip, 1 = failure, 2 = refused."""
    now = now or datetime.now(ZoneInfo("UTC"))
    if refuse_quiet_hours(now, is_trading_day):
        logger.error("drift: refusing to run during 07:30-16:15 ET on a NYSE trading day")
        return 2
    alarm = _arm_timeout(max_minutes)
    try:
        if load_fn is None:
            dsn = os.environ.get(DB_ENV, "").strip()
            if not dsn:
                logger.warning("drift: %s is not set (read-only DB credential) — skipped "
                               "(status no_database)", DB_ENV)
                return 0

            def _load(dd: date | None, sc: str | None, nn: datetime
                      ) -> tuple[LiveSession | None, Decimal]:
                return load_live_session(dsn, dd, sc, nn)
            load_fn = _load
        live, pnl_since = load_fn(d, scope or os.environ.get(SCOPE_ENV) or None, now)
        if live is None:
            logger.warning("drift: no completed live session%s — skipped (status no_session)",
                           f" for {d}" if d else "")
            return 0
        if live_equity_fn is None and equity is None:
            live_equity_fn = _default_live_equity(now)
        eq = resolve_equity(equity, live_equity_fn, pnl_since)
        if bars_fn is None:
            root = default_data_root()

            def _bars(dd: date, syms: list[str]) -> tuple[list[dict[str, Any]], str | None]:
                return ensure_minute_bars(dd, syms, root=root)
            bars_fn = _bars
        report = compute_report(live, equity=eq, bars_fn=bars_fn, replay_fn=replay_fn,
                                engine_digest_fn=engine_digest_fn, now=now)
        report["engine_ref"] = _engine_ref()
        path = out or default_out_dir() / f"{live.session_date.isoformat()}.json"
        write_report(path, report)
        if report.get("status") == "ok":
            logger.info("drift %s skip-lever replays: %s", report["date"], post_skip_replays(report))
        m = report.get("metrics", {})
        logger.info("drift %s status=%s decision_parity=%s entry_match=%s exit_match=%s "
                    "pnl_live=%s pnl_sim_cons=%s pnl_sim_opt=%s -> %s",
                    report["date"], report["status"], m.get("decision_parity"),
                    m.get("entry_match_rate"), m.get("exit_reason_match_rate"),
                    m.get("pnl_live"), m.get("pnl_sim_conservative"),
                    m.get("pnl_sim_optimistic"), path)
        return 0
    except DriftTimeout:
        logger.error("drift: --max-minutes %s elapsed — aborted, no report", max_minutes)
        return 1
    except Exception as exc:  # noqa: BLE001 — never stop the nightly; report the failure
        logger.exception("drift failed: %s", exc)
        return 1
    finally:
        alarm()


def _default_live_equity(now: datetime) -> Callable[[], tuple[Decimal, str]] | None:
    from backtest.experiment_runner import (  # noqa: PLC0415
        EQUITY_KEY_ENV,
        _is_trading_day,
        fetch_live_equity,
    )
    if not os.environ.get(EQUITY_KEY_ENV, "").strip():
        return None
    return lambda: fetch_live_equity(now, _is_trading_day)


def _arm_timeout(max_minutes: float | None) -> Callable[[], None]:
    """SIGALRM-based bound (main thread, POSIX); returns the disarm function."""
    import signal  # noqa: PLC0415
    import threading  # noqa: PLC0415
    if not max_minutes or max_minutes <= 0 or not hasattr(signal, "SIGALRM") \
            or threading.current_thread() is not threading.main_thread():
        return lambda: None

    def _raise(_sig: int, _frame: Any) -> None:
        raise DriftTimeout()

    old = signal.signal(signal.SIGALRM, _raise)
    signal.setitimer(signal.ITIMER_REAL, max_minutes * 60.0)

    def _disarm() -> None:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    return _disarm


__all__ = [
    "DriftSkip", "LiveSession", "SimSymbol", "aggregate", "build_comparison",
    "compute_report", "diff_symbol", "ensure_minute_bars", "load_live_session",
    "parse_live_session", "pick_latest_completed", "replay", "resolve_equity", "run",
    "sim_from_engine_output", "write_report",
]
