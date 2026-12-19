"""Day-by-day event-driven backtest engine.

Spec §5. Processes one trading day at a time. No overnight positions.
All fills use 1-minute bars. Trade log is deterministic (same data + config → same CSV).

Results are labelled BAR_MODELED throughout.
"""

from __future__ import annotations

import csv
import dataclasses
import logging
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

LABEL = "BAR_MODELED"


@dataclass
class TradeRecord:
    date: str
    symbol: str
    side: str
    rvol: str
    rvol_rank: int
    atr14: str
    or_open: str
    or_high: str
    or_low: str
    or_volume: int
    signal_time: str
    entry_time: str
    entry_price: str
    qty: int
    stop_initial: str
    target: str
    exit_time: str
    exit_price: str
    exit_reason: str
    gross_pnl: str
    commission: str
    fees: str
    slippage_cost: str
    net_pnl: str
    r_multiple: str
    binding_constraint: str
    same_bar_ambiguity: bool
    equity_before: str
    entry_type: str = "stop"        # stop (paper) | breakout | retest | etf_market
    entry_ambiguity: bool = False   # confirmation outcome depends on intra-bar timing


@dataclass
class RejectionRecord:
    date: str
    symbol: str
    time: str
    reason: str


@dataclass
class DayResult:
    date: str
    trades: list[TradeRecord] = field(default_factory=list)
    rejections: list[RejectionRecord] = field(default_factory=list)
    equity_start: Decimal = Decimal("0")
    equity_end: Decimal = Decimal("0")


_TRADE_FIELDS = [
    "date", "symbol", "side", "rvol", "rvol_rank", "atr14",
    "or_open", "or_high", "or_low", "or_volume",
    "signal_time", "entry_time", "entry_price", "qty",
    "stop_initial", "target", "exit_time", "exit_price", "exit_reason",
    "gross_pnl", "commission", "fees", "slippage_cost", "net_pnl",
    "r_multiple", "binding_constraint", "same_bar_ambiguity", "equity_before",
    "entry_type", "entry_ambiguity",
]
_REJECTION_FIELDS = ["date", "symbol", "time", "reason"]



MarkIndex = tuple[list[datetime], list[Decimal]]


def realized_r_multiple(net_pnl: Decimal, entry_price: Decimal, stop: Decimal, qty: int) -> float:
    """Net P&L in units of the risk actually taken: ``|fill - initial stop| * qty``.

    R used to divide by the sizing-time ``rshare`` (worst planned entry - stop + cost
    reserve). When the fill and the planned price diverged (gaps, halts, re-triggers)
    that denominator was far smaller than the real risk and single trades reported
    +375R, inflating expectancy. The realised denominator is what the trade risked.
    """
    risk_per_share = abs(entry_price - stop)
    if risk_per_share <= 0 or qty <= 0:
        return 0.0
    return float(net_pnl) / (float(risk_per_share) * qty)


def build_mark_index(bars: list[dict[str, Any]]) -> MarkIndex:
    """Per-symbol mark-to-market index, in bar order. Pure.

    ``ends[i]`` is the running max of bar end times (bar ts + 1 min) over bars 0..i and
    ``closes[i]`` the close of bar i. ``mark_at`` then returns the close of the last bar of
    the longest prefix that has entirely ended by t — exactly what a scan that stops at the
    first not-yet-ended bar returns, as a bisect instead of a linear scan per sizing call.
    """
    from backtest.live_entry import parse_ts  # noqa: PLC0415

    ends: list[datetime] = []
    closes: list[Decimal] = []
    for b in bars:
        end = parse_ts(b["ts"]) + timedelta(minutes=1)
        ends.append(end if not ends or end > ends[-1] else ends[-1])
        closes.append(Decimal(str(b["close"])))
    return ends, closes


def mark_at(index: MarkIndex | None, t: datetime, fallback: Decimal) -> Decimal:
    """Last close of a bar ended by t (see ``build_mark_index``); fallback if none. Pure."""
    if index is None:
        return fallback
    k = bisect_right(index[0], t)
    return index[1][k - 1] if k else fallback

def _load_minute_bars(d: date) -> list[dict]:  # type: ignore[type-arg]
    """Load 1-min bars for date d. Returns empty list if no file."""
    from backtest.cache import DATA_ROOT, read_parquet  # noqa: PLC0415

    path = DATA_ROOT / "minute" / str(d.year) / f"{d.isoformat()}.parquet"
    if not path.exists():
        return []
    try:
        df = read_parquet(path)
        bars = []
        for _, row in df.sort_values("ts").iterrows():
            bars.append({
                "ts": str(row["ts"]),
                "open": Decimal(str(row["open"])),
                "high": Decimal(str(row["high"])),
                "low": Decimal(str(row["low"])),
                "close": Decimal(str(row["close"])),
                "volume": int(row.get("volume", 0) or 0),
                "symbol": str(row["symbol"]),
            })
        return bars
    except Exception as exc:
        # unreadable / malformed day file: the day runs as MISSING_BARS (logged with traceback)
        logger.warning("Failed to load minute bars for %s: %s", d, exc, exc_info=True)
        return []


def _bars_for_symbol(all_bars: list[dict], symbol: str) -> list[dict]:  # type: ignore[type-arg]
    return [b for b in all_bars if b["symbol"] == symbol]


def _bars_after_ts(bars: list[dict], ts: str) -> list[dict]:  # type: ignore[type-arg]
    """Return bars with ts > given ts (strictly after)."""
    return [b for b in bars if b["ts"] > ts]


def _or_finalization_ts(d: date) -> str:
    """Return the UTC ISO timestamp of OR finalization (09:35 ET)."""
    from zoneinfo import ZoneInfo  # noqa: PLC0415
    ET = ZoneInfo("America/New_York")
    dt_et = datetime(d.year, d.month, d.day, 9, 35, 0, tzinfo=ET)
    return dt_et.astimezone(ZoneInfo("UTC")).isoformat()


def _eod_ts(d: date, eod_exit_min_before_close: int) -> tuple[str, bool]:
    """Return (eod_bar_ts, eod_exit_at_close).

    eod_exit_at_close=True means exit at close of last bar (paper mode: eod_exit_min=0).
    eod_exit_at_close=False means exit at open of the bar labelled eod_ts.
    """

    from backtest.calendar import session_times  # noqa: PLC0415
    _, close_dt = session_times(d)
    if eod_exit_min_before_close == 0:
        return close_dt.isoformat(), True
    eod_dt = close_dt - timedelta(minutes=eod_exit_min_before_close)
    return eod_dt.isoformat(), False


def _entry_cutoff_ts(d: date, entry_cutoff_min_before_close: int) -> str | None:
    """Return ISO ts before which entries are allowed. None if no cutoff."""
    if entry_cutoff_min_before_close == 0:
        return None
    from backtest.calendar import session_times  # noqa: PLC0415
    _, close_dt = session_times(d)
    cutoff = close_dt - timedelta(minutes=entry_cutoff_min_before_close)
    return cutoff.isoformat()


def _daily_closes(symbol: str, start: date, end: date) -> list[tuple[date, float]]:
    """Daily closes for ``symbol`` from the cached daily bars, oldest first.

    Covers the year before ``start`` through ``end`` (enough for the 310-calendar-day
    SMA200 window live uses). Callers filter to dates < d — no look-ahead.
    """
    import pandas as pd  # noqa: PLC0415

    from backtest.cache import DATA_ROOT  # noqa: PLC0415

    out: list[tuple[date, float]] = []
    # regime cache (backtest/download.download_regime_daily): longer SPY / VIXY history so
    # the 200-session mean exists from the first backtest day; daily/ wins on overlap
    regime_file = DATA_ROOT / "daily_regime" / f"{symbol}.parquet"
    extra: dict[date, float] = {}
    if regime_file.exists():
        try:
            rdf = pd.read_parquet(regime_file, engine="pyarrow")
            for dd, c in zip(rdf["date"], rdf["close"], strict=True):
                extra[date.fromisoformat(str(dd)[:10])] = float(c)
        except Exception as exc:
            logger.warning("regime daily closes %s unreadable: %s", symbol, exc, exc_info=True)
    for yr in range(start.year - 1, end.year + 1):
        p = DATA_ROOT / "daily" / f"{yr}.parquet"
        if not p.exists():
            continue
        try:
            df = pd.read_parquet(p, engine="pyarrow", filters=[("symbol", "==", symbol)])
        except Exception as exc:
            logger.warning("daily closes %s %d unreadable: %s", symbol, yr, exc, exc_info=True)
            continue
        for dd, c in zip(df["date"], df["close"], strict=True):
            out.append((date.fromisoformat(str(dd)[:10]), float(c)))
    have = {d for d, _ in out}
    out += [(d, c) for d, c in extra.items() if d not in have and d <= end]
    out.sort()
    return out


def _agi_max_haircut(agi_sizing: str) -> bool:
    if agi_sizing not in ("off", "max_haircut"):
        raise ValueError(f"agi_sizing must be 'off' or 'max_haircut', got {agi_sizing!r}")
    return bool(agi_sizing == "max_haircut")


def _production_entry_candidates(
    candidates: list[Any],
    by_sym: dict[str, list[dict]],  # type: ignore[type-arg]
    params: Any,
    fin_iso: str,
    reject: Callable[[str, str, str], None],
) -> tuple[list[Any], int]:
    """(EntryCandidates with live entry limit / stop, candidates without minute bars)."""
    from app.research.alt_orb import (  # noqa: PLC0415
        entry_limit_price,
        stop_at_or_low,
        stop_reference_price,
    )
    from backtest.live_entry import EntryCandidate  # noqa: PLC0415

    ecands: list[EntryCandidate] = []
    n_missing = 0
    for c in candidates:
        if not by_sym.get(c.symbol):
            reject(c.symbol, fin_iso, "MISSING_BARS")
            n_missing += 1
            continue
        try:
            lim = entry_limit_price(c.or_high, c.atr14)
        except ValueError:
            lim = None
        try:
            if params.stop_mode == "or_low":
                stop = stop_at_or_low(c.or_low)  # orb_or_collection.py:96
            else:
                stop = stop_reference_price(lim or c.or_high, c.atr14)
        except (ValueError, TypeError):
            reject(c.symbol, fin_iso, "STOP_CALC_ERROR")
            continue
        ecands.append(EntryCandidate(
            symbol=c.symbol, or_high=c.or_high, or_low=c.or_low, atr14=c.atr14,
            is_bullish=bool(getattr(c, "is_bullish", c.or_close > c.or_open)),
            is_etf_floor=bool(getattr(c, "is_etf_floor", False)),
            prior_close=c.prior_close, entry_limit=lim, stop_reference=stop, payload=c,
        ))
    return ecands, n_missing


_ONE_MIN = timedelta(minutes=1)


class _ProductionDay:
    """The live book of one production session: the sizer and the order/fill callbacks
    ``simulate_entries`` drives, plus the daily-loss-limit flatten.

    Positions are concurrent: every sizing decision sees the open risk, gross/symbol
    notional, reserved cash and mark-to-market equity of the orders and positions live at
    that instant, exactly the inputs ``_compute_entry_allocation`` reads.
    """

    def __init__(
        self, *, config: Any, d: date, equity_start: Decimal, bear_regime: bool,
        vix_stress_flag: bool, agi_max: bool, fill_mode: str, exit_order: str,
        loss_limit: Decimal | None, reject: Callable[[str, str, str], None],
        by_sym: dict[str, list[dict]],  # type: ignore[type-arg]
        first_bar: datetime, close_dt: datetime,
    ) -> None:
        from backtest.live_entry import parse_ts  # noqa: PLC0415

        self.params = config.params
        self.costs = config.costs
        self.d = d
        self.equity_start = equity_start
        self.bear_regime = bear_regime
        self.vix_stress_flag = vix_stress_flag
        self.agi_max = agi_max
        self.reject = reject
        self.by_sym = by_sym
        self.close_dt = close_dt
        self.fill_mode = fill_mode
        self.exit_order = exit_order
        self.eod_bar_ts, self.eod_at_close = _eod_ts(d, self.params.eod_exit_min_before_close)
        self.sps: Decimal = getattr(self.costs, "slippage_per_share", Decimal("0")) or Decimal("0")
        self.mark_index = {sym: build_mark_index(bars) for sym, bars in by_sym.items()}
        # live book: orders (unfilled) and positions (filled), all non-terminal until exit
        self.orders: dict[str, dict[str, Any]] = {}
        self.positions: list[dict[str, Any]] = []
        # ── live daily loss limit (app/orb_risk.risk_tick every RISK_TICK_SECONDS=15 and
        # the entry gate orb_entry -> orb_signal._check_daily_loss_limit) ─────────────────
        # session P&L = realized gross P&L of closed positions ((avg_exit - avg_entry) *
        # qty, orb_monitor) + broker unrealized P&L of open ones; <= -limit blocks every
        # later entry and flattens: outstanding entry orders are cancelled and every
        # position is sold at market (orb_risk.flatten_session -> orb_eod.eod_liquidation).
        # Evaluated at every bar boundary tau; a breach decided at tau sells at the open of
        # each symbol's bar tau (exit slippage like every market exit), cancels orders
        # still resting at tau and rejects decisions at t >= tau. The live tick samples the
        # broker mark 4x a minute, which 1-minute bars cannot reproduce, so the mark inside
        # the bar that ended at tau is the exit_order bracket: stop_first -> the bar's
        # adverse extreme (low; earliest possible breach), target_first -> its favourable
        # extreme (high; latest).
        self.loss_limit = loss_limit
        self.bar_at = {sym: {parse_ts(b["ts"]): b for b in bars}
                       for sym, bars in by_sym.items()}
        self.breach_at: datetime | None = None
        self.breach_checked: datetime = first_bar

    # ── marks and book ──────────────────────────────────────────────────────────────
    def _mark(self, sym: str, t: datetime, fallback: Decimal) -> Decimal:
        return mark_at(self.mark_index.get(sym), t, fallback)

    def _book(self, t: datetime) -> dict[str, Any]:
        positions, orders = self.positions, self.orders
        live_pos = [p for p in positions if t <= p["exit_dt"]]
        realized = sum((p["net_pnl"] for p in positions if t > p["exit_dt"]), Decimal("0"))
        held = sum((p["fill"] * p["qty"] for p in live_pos), Decimal("0"))
        mtm = sum((self._mark(p["sym"], t, p["fill"]) * p["qty"] for p in live_pos),
                  Decimal("0"))
        cash = self.equity_start + realized - held
        reserved = sum((o["worst"] * o["qty"] for o in orders.values()), Decimal("0"))
        planned = [(p["sym"], p["worst"], p["qty"], p["risk"]) for p in live_pos] + [
            (s, o["worst"], o["qty"], o["risk"]) for s, o in orders.items()
        ]
        return {
            "equity": cash + mtm, "cash_free": max(Decimal("0"), cash - reserved),
            "planned": planned,
        }

    # ── daily loss limit ────────────────────────────────────────────────────────────
    def _mark_for_limit(self, p: dict[str, Any], tau: datetime) -> Decimal:
        b = self.bar_at.get(p["sym"], {}).get(tau - _ONE_MIN)
        if b is None:
            return self._mark(p["sym"], tau, p["fill"])
        return Decimal(str(b["high"] if self.exit_order == "target_first" else b["low"]))

    def _session_pnl_at(self, tau: datetime) -> Decimal:
        pnl = Decimal("0")
        for p in self.positions:
            if p["fill_dt"] + _ONE_MIN > tau:
                continue
            if p["exit_dt"] + _ONE_MIN <= tau:
                pnl += (p["exit_px"] - p["fill"]) * p["qty"]
            else:
                pnl += (self._mark_for_limit(p, tau) - p["fill"]) * p["qty"]
        return pnl

    def breach_by(self, upto: datetime) -> datetime | None:
        """First bar boundary <= upto at which the session P&L breached the limit."""
        if self.loss_limit is None or self.breach_at is not None:
            return self.breach_at
        tau = self.breach_checked + _ONE_MIN
        while tau <= min(upto, self.close_dt):
            self.breach_checked = tau
            if self.positions and self._session_pnl_at(tau) <= self.loss_limit:
                self.breach_at = tau
                break
            tau += _ONE_MIN
        return self.breach_at

    # ── simulate_entries callbacks ──────────────────────────────────────────────────
    def sizer(self, c: Any, t: datetime, worst: Decimal, stop: Decimal) -> Any:
        from backtest.live_entry import SizingDecision  # noqa: PLC0415
        from backtest.sizing import allocate_params  # noqa: PLC0415

        params = self.params
        hit = self.breach_by(t)
        if hit is not None and hit <= t:
            return SizingDecision(0, Decimal("0"), "DAILY_LOSS_LIMIT_REACHED")
        book = self._book(t)
        n_open = len(book["planned"])
        if params.max_open_positions is not None and n_open >= params.max_open_positions:
            return SizingDecision(0, Decimal("0"), "MAX_OPEN_POSITIONS")
        open_risk = sum((r for _, _, _, r in book["planned"]), Decimal("0"))
        gross = sum((w * q for _, w, q, _ in book["planned"]), Decimal("0"))
        sym_used = sum((w * q for s, w, q, _ in book["planned"] if s == c.symbol), Decimal("0"))
        sz = allocate_params(
            params=params, equity=book["equity"], cash_free=book["cash_free"],
            open_risk_usd=open_risk, symbol_used_usd=sym_used, gross_used_usd=gross,
            worst_entry_price=worst, stop_price=stop, or_volume=c.payload.or_volume,
        )
        if sz.quantity <= 0:
            return SizingDecision(0, Decimal("0"), f"ZERO_QTY:{sz.binding}", sz)
        if sz.quantity < params.min_quantity:
            return SizingDecision(0, Decimal("0"), f"BELOW_MIN_QTY:{sz.quantity}", sz)
        return self._live_entry_size(worst, stop, sz, book["equity"], n_open)

    def _live_entry_size(
        self, worst: Decimal, stop: Decimal, sz: Any, equity: Decimal, n_open: int
    ) -> Any:
        """``compute_entry_size`` on the allocation (regime / alt-agi haircuts)."""
        from app.orb_entry import compute_entry_size  # noqa: PLC0415
        from backtest.live_entry import SizingDecision  # noqa: PLC0415

        params = self.params
        agi_max = self.agi_max
        base_risk = (worst - stop) * sz.quantity  # orb_entry._compute_entry_allocation
        es = compute_entry_size(
            base_qty=sz.quantity, base_planned_risk=base_risk,
            risk_budget=params.risk_per_trade * equity,
            # agi_sizing bracket (live ALT_AGI_CONSUMER_MODE=active_paper, no historical
            # alt-agi records): "off" = gate inactive (factor 1); "max_haircut" = the
            # smallest size live can produce — direction/tail factors at the 0.5 regime
            # floor and the 85% deterministic-model haircut when heavily deployed.
            # max_haircut also takes the doubtful tier (×0.5, floored at the minimum
            # quantity like live) — the smallest live size; there are no historical tiers,
            # so "off" stays "unranked".
            gate_active=agi_max, intel_tier="doubtful" if agi_max else "unranked",
            spy_below_sma200=self.bear_regime, vix_stress=self.vix_stress_flag,
            agi_direction_multiplier=0.5 if agi_max else 1.0,
            agi_tail_multiplier=0.5 if agi_max else 1.0,
            predicted_return_pct=None, intel_model_tier="deterministic" if agi_max else "",
            open_positions=n_open, max_open_positions=params.max_open_positions or 0,
            min_quantity=params.min_quantity,
        )
        if es.rejection_reason is not None:
            return SizingDecision(0, Decimal("0"), es.rejection_reason, sz)
        return SizingDecision(es.quantity, es.planned_risk, None, sz)

    def on_order(self, c: Any, t: datetime, worst: Decimal, qty: int,
                 risk: Decimal) -> None:
        self.orders[c.symbol] = {"worst": worst, "qty": qty, "risk": risk}

    def on_cancel(self, c: Any, t: datetime) -> None:
        self.orders.pop(c.symbol, None)

    def on_reject(self, sym: str, t: datetime, reason: str) -> None:
        from zoneinfo import ZoneInfo  # noqa: PLC0415
        self.reject(sym, t.astimezone(ZoneInfo("UTC")).isoformat(), reason)

    def _record(self, p: dict[str, Any], xf: Any) -> tuple[TradeRecord, Decimal]:
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        from backtest.costs import (  # noqa: PLC0415
            entry_commission,
            exit_costs_total,
            sec_fee,
            slippage_dollars,
            taf,
        )

        costs, sps = self.costs, self.sps
        ev = p["ev"]
        cand = ev.cand.payload
        qty, entry_price, stop, target = p["qty"], p["fill"], p["stop"], p["target"]
        exit_price = xf.exit_price - sps
        total_comm = entry_commission(costs, qty) + exit_costs_total(costs, qty, exit_price)
        fees_total = sec_fee(costs, exit_price * Decimal(qty)) + taf(costs, qty)
        slip = Decimal("0")
        if ev.order_type == "market":
            slip += slippage_dollars(costs, qty, entry_price, costs.slippage_ticks_entry)
        slip += slippage_dollars(costs, qty, exit_price, costs.slippage_ticks_exit)
        slip += 2 * sps * Decimal(qty)
        gross_pnl = (exit_price - entry_price) * Decimal(qty)
        net_pnl = gross_pnl - total_comm - fees_total
        r_mult = realized_r_multiple(net_pnl, entry_price, stop, qty)
        rec = TradeRecord(
            date=self.d.isoformat(), symbol=cand.symbol, side="long", rvol=str(cand.rvol),
            rvol_rank=cand.rvol_rank, atr14=str(cand.atr14), or_open=str(cand.or_open),
            or_high=str(cand.or_high), or_low=str(cand.or_low), or_volume=cand.or_volume,
            signal_time=ev.signal_ts.astimezone(ZoneInfo("UTC")).isoformat(),
            entry_time=p["entry_ts"], entry_price=str(entry_price), qty=qty,
            stop_initial=str(stop), target=str(target) if target else "",
            exit_time=xf.exit_ts, exit_price=str(exit_price), exit_reason=xf.exit_reason,
            gross_pnl=str(gross_pnl), commission=str(total_comm), fees=str(fees_total),
            slippage_cost=str(slip), net_pnl=str(net_pnl), r_multiple=str(round(r_mult, 4)),
            binding_constraint=ev.sizing_info.binding if ev.sizing_info is not None else "",
            same_bar_ambiguity=xf.same_bar_ambiguity, equity_before=str(self.equity_start),
            entry_type=ev.entry_type, entry_ambiguity=ev.confirm_ambiguous,
        )
        return rec, net_pnl

    def on_fill(self, ev: Any) -> None:
        from backtest.fills import try_exit  # noqa: PLC0415
        from backtest.live_entry import parse_ts  # noqa: PLC0415

        params, costs, sps = self.params, self.costs, self.sps
        c = ev.cand
        self.orders.pop(c.symbol, None)
        entry_bar = ev.fill_bar
        entry_ts = str(entry_bar["ts"])
        fill_dt = parse_ts(entry_ts)
        hit = self.breach_by(fill_dt)
        if hit is not None and hit <= fill_dt:
            # the flatten at `hit` cancelled this order before it filled
            self.reject(c.symbol, entry_ts, "DAILY_LOSS_FLATTEN_CANCELLED")
            return
        qty = ev.quantity
        entry_price = ev.fill_price + sps
        assert c.stop_reference is not None
        stop = c.stop_reference  # OTO stop leg at the planned stop (orb_entry.py:574)
        target: Decimal | None = None
        if params.profit_target_r is not None:
            target = entry_price + params.profit_target_r * (entry_price - stop)
        exit_bars = [b for b in self.by_sym[c.symbol] if parse_ts(b["ts"]) > fill_dt]
        xf = try_exit(
            bars=exit_bars, side="long", entry_bar_ts=entry_ts, entry_bar=entry_bar,
            entry_price=entry_price, stop=stop, target=target,
            breakeven_at_r=params.breakeven_at_r, eod_ts=self.eod_bar_ts,
            eod_exit_at_close=self.eod_at_close, slippage_ticks_exit=costs.slippage_ticks_exit,
            slippage_bps=costs.slippage_bps_extra, fill_mode=self.fill_mode,
            exit_order=self.exit_order,
        )
        p: dict[str, Any] = {
            "sym": c.symbol, "worst": ev.worst_entry, "qty": qty, "risk": ev.planned_risk,
            "fill": entry_price, "fill_dt": fill_dt, "exit_dt": parse_ts(xf.exit_ts),
            "exit_px": xf.exit_price - sps, "ev": ev, "entry_ts": entry_ts, "stop": stop,
            "target": target,
        }
        p["record"], p["net_pnl"] = self._record(p, xf)
        self.positions.append(p)

    def flatten(self, tau: datetime) -> None:
        """Apply a daily-loss flatten decided at bar boundary tau (see breach_by)."""
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        from backtest.fills import ExitFill  # noqa: PLC0415
        from backtest.live_entry import parse_ts  # noqa: PLC0415

        costs = self.costs
        for p in self.positions:
            if p["fill_dt"] + _ONE_MIN > tau or p["exit_dt"] < tau:
                continue  # not held at tau (fills after tau were cancelled) / already out
            bars = self.by_sym[p["sym"]]
            nxt = next((b for b in bars if parse_ts(b["ts"]) >= tau), None)
            if nxt is not None:
                px, ts = Decimal(str(nxt["open"])), str(nxt["ts"])
            else:  # no later trade: the last known price
                px = self._mark(p["sym"], tau, p["fill"])
                ts = tau.astimezone(ZoneInfo("UTC")).isoformat()
            tick = Decimal("0.01") if px >= Decimal("1") else Decimal("0.0001")
            adj = tick * costs.slippage_ticks_exit
            if costs.slippage_bps_extra > 0:
                adj += costs.slippage_bps_extra * Decimal("0.0001") * px
            xf = ExitFill(px - adj, ts, "DAILY_LOSS_FLATTEN", False)
            p["exit_dt"], p["exit_px"] = parse_ts(ts), xf.exit_price - self.sps
            p["record"], p["net_pnl"] = self._record(p, xf)

    def market_slippage(self, price: Decimal) -> Decimal:
        costs = self.costs
        tick = Decimal("0.01") if price >= Decimal("1") else Decimal("0.0001")
        adj: Decimal = tick * costs.slippage_ticks_entry
        if costs.slippage_bps_extra > 0:
            adj += costs.slippage_bps_extra * Decimal("0.0001") * price
        return adj


def _run_day_production(
    *,
    config: RunConfig,  # type: ignore[name-defined]  # noqa: F821
    d: date,
    candidates: list[Any],
    all_bars: list[dict],  # type: ignore[type-arg]
    equity_start: Decimal,
    bear_regime: bool,
    vix_stress_flag: bool,
    spy_prior_close: Decimal | None,
    reject: Callable[[str, str, str], None],
) -> tuple[list[TradeRecord], Any, int]:
    """One session of the live entry path (backtest/live_entry.py) with live sizing.

    Positions are concurrent: every sizing decision sees the open risk, gross/symbol
    notional, reserved cash and mark-to-market equity of the orders and positions live at
    that instant, exactly the inputs ``_compute_entry_allocation`` reads. Returns
    (trades in entry order, counters, candidates without minute bars).
    """
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    from backtest.calendar import session_times  # noqa: PLC0415
    from backtest.live_entry import (  # noqa: PLC0415
        DayContext,
        parse_ts,
        simulate_entries,
    )

    params = config.params
    fill_mode = getattr(params, "fill_mode", "touch")
    exit_order = getattr(params, "exit_order", "stop_first")
    agi_sizing = getattr(params, "agi_sizing", "off")
    agi_max = _agi_max_haircut(agi_sizing)
    # daily loss limit: see _ProductionDay (breach_by / flatten)
    loss_limit = (None if params.daily_loss_limit_usd is None
                  else -abs(params.daily_loss_limit_usd))
    et = ZoneInfo("America/New_York")
    _, close_dt = session_times(d)
    first_bar = datetime(d.year, d.month, d.day, 9, 35, tzinfo=et)
    finalized_at = datetime(d.year, d.month, d.day, 9, 35, 30, tzinfo=et)
    cutoff = close_dt - timedelta(minutes=params.entry_cutoff_min_before_close)

    by_sym: dict[str, list[dict]] = {}  # type: ignore[type-arg]
    for b in all_bars:
        by_sym.setdefault(b["symbol"], []).append(b)
    spy_bars = {parse_ts(b["ts"]): b for b in by_sym.get("SPY", [])}

    fin_iso = finalized_at.astimezone(ZoneInfo("UTC")).isoformat()
    ecands, n_missing = _production_entry_candidates(candidates, by_sym, params, fin_iso,
                                                     reject)

    day = _ProductionDay(
        config=config, d=d, equity_start=equity_start, bear_regime=bear_regime,
        vix_stress_flag=vix_stress_flag, agi_max=agi_max, fill_mode=fill_mode,
        exit_order=exit_order, loss_limit=loss_limit, reject=reject, by_sym=by_sym,
        first_bar=first_bar, close_dt=close_dt,
    )
    ctx = DayContext(
        session_close=close_dt, finalized_at=finalized_at, entry_cutoff=cutoff,
        first_bar=first_bar, spy_prior_close=spy_prior_close, rs_filter=params.rs_filter,
        rs_tolerance=params.rs_tolerance, entry_ttl_seconds=params.entry_ttl_seconds,
        retest_ttl_seconds=params.retest_ttl_seconds, confirm_seconds=params.confirm_seconds,
        ambiguity_mode=getattr(params, "ambiguity_mode", "conservative"),
        market_slippage=day.market_slippage, fill_mode=fill_mode,
    )
    counters = simulate_entries(ecands, by_sym, spy_bars, ctx, day.sizer, day.on_order,
                                day.on_cancel, day.on_fill, day.on_reject)
    hit = day.breach_by(close_dt)
    if hit is not None:
        day.flatten(hit)
    trades = [p["record"] for p in day.positions]
    trades.sort(key=lambda tr: (parse_ts(tr.entry_time), tr.rvol_rank))
    return trades, counters, n_missing


def _playbook_flags(config: Any, days: list[date]) -> dict[date, dict[str, bool]]:
    """Regime playbook: the same point-in-time flags the experiment runner measures on."""
    from backtest.regime import CONDITIONS, regime_flags  # noqa: PLC0415
    if config.playbook_when not in CONDITIONS:
        raise ValueError(f"unknown playbook condition {config.playbook_when!r}")
    if not config.playbook_set:
        raise ValueError("a playbook needs at least one parameter")
    return regime_flags(config.start, config.end, days)


def _session_config(
    base_config: Any, playbook_flags: dict[date, dict[str, bool]], d: date
) -> Any:
    """Per-session config: the playbook's values on its regime sessions."""
    if playbook_flags.get(d, {}).get(str(base_config.playbook_when)):
        params = dataclasses.replace(base_config.params, **dict(base_config.playbook_set))
        return dataclasses.replace(base_config, params=params)
    return base_config


@dataclass
class _PaperBook:
    """Paper-mode portfolio state for one session."""

    # cash_free: for paper mode (max_leverage > 1) we don't track cash tightly
    cash_free: Decimal
    open_risk_usd: Decimal = Decimal("0")
    gross_used_usd: Decimal = Decimal("0")
    sym_used_usd: dict[str, Decimal] = field(default_factory=dict)
    day_pnl: Decimal = Decimal("0")


@dataclass(frozen=True)
class _PaperDay:
    """Per-session constants of the paper-mode (resting stop) entry path."""

    config: Any
    d: date
    or_fin_ts: str
    eod_bar_ts: str
    eod_at_close: bool
    cutoff_ts: str | None
    size_eq: Decimal
    bear_regime: bool
    equity_before: Decimal
    reject: Callable[[str, str, str], None]


def _paper_stop_price(params: Any, cand: Any, worst_entry: Decimal) -> Decimal:
    from app.research.alt_orb import stop_at_or_low  # noqa: PLC0415

    if params.stop_mode == "or_low":
        # stop at the OR boundary — natural ORB invalidation level
        return (
            stop_at_or_low(cand.or_low)
            if cand.side == "long"
            else stop_at_or_low(cand.or_high)
        )
    return atr_fraction_stop(worst_entry, cand.atr14, cand.side, params.stop_atr_fraction)


def atr_fraction_stop(entry: Decimal, atr: Decimal, side: str, fraction: Decimal) -> Decimal:
    """Stop ``fraction * ATR14`` beyond the entry on the losing side, on a valid tick.

    Long: below the entry, rounded down. Short: above the entry, rounded up. (The live
    ``alt_orb.stop_reference_price`` is long-only and hard-codes 0.10, which put short
    stops on the profit side and ignored ``stop_atr_fraction``.)
    """
    from app.research.alt_orb import tick_round_down  # noqa: PLC0415

    if atr <= 0 or entry <= 0:
        raise ValueError(f"entry and atr must be positive, got entry={entry} atr={atr}")
    offset = Decimal(fraction) * atr
    if side == "long":
        stop = tick_round_down(entry - offset)
        if stop <= 0:
            raise ValueError(f"stop price {stop} <= 0")
        return stop
    raw = entry + offset
    tick = Decimal("0.01") if raw >= 1 else Decimal("0.0001")
    rounded_down = tick_round_down(raw)
    return rounded_down if rounded_down == raw else rounded_down + tick


def _paper_size(
    pd: _PaperDay, cand: Any, book: _PaperBook
) -> tuple[Any, int, Decimal] | None:
    """(sizing, qty, stop_price) for a candidate, or None after recording the rejection."""
    from backtest.sizing import allocate_params  # noqa: PLC0415

    params = pd.config.params
    sym = cand.symbol
    # Sizing (worst entry = or_high for long, or_low for short)
    worst_entry = cand.or_high if cand.side == "long" else cand.or_low
    try:
        stop_price = _paper_stop_price(params, cand, worst_entry)
    except (ValueError, TypeError, ArithmeticError):
        pd.reject(sym, pd.or_fin_ts, "STOP_CALC_ERROR")
        return None

    sizing = allocate_params(
        params=params,
        equity=pd.size_eq,
        cash_free=book.cash_free,
        open_risk_usd=book.open_risk_usd,
        symbol_used_usd=book.sym_used_usd.get(sym, Decimal("0")),
        gross_used_usd=book.gross_used_usd,
        worst_entry_price=worst_entry,
        stop_price=stop_price,
        side=cand.side,
        or_volume=cand.or_volume,
    )

    if sizing.quantity < 1:
        pd.reject(sym, pd.or_fin_ts, f"ZERO_QTY:{sizing.binding}")
        return None

    qty = sizing.quantity

    # Bear-regime size reduction: SPY < SMA200 → half position size
    if pd.bear_regime:
        qty = max(0, qty // 2)

    # Minimum quantity gate
    if qty < params.min_quantity:
        pd.reject(sym, pd.or_fin_ts, f"BELOW_MIN_QTY:{qty}")
        return None
    return sizing, qty, stop_price


def _paper_trade_record(
    pd: _PaperDay, cand: Any, *, entry_ts: str, entry_price: Decimal, qty: int,
    actual_stop: Decimal, target: Decimal | None, xf: Any, sizing: Any, sps: Decimal,
) -> tuple[TradeRecord, Decimal, Decimal]:
    """(trade, net_pnl, gross_pnl) for a closed paper-mode position."""
    from backtest.costs import (  # noqa: PLC0415
        entry_commission,
        exit_costs_total,
        sec_fee,
        slippage_dollars,
        taf,
    )

    costs = pd.config.costs
    exit_price = xf.exit_price
    if sps:
        exit_price = exit_price - sps if cand.side == "long" else exit_price + sps

    # Costs
    entry_comm = entry_commission(costs, qty)
    ex_comm = exit_costs_total(costs, qty, exit_price)
    total_comm = entry_comm + ex_comm

    # Fees (SEC + TAF only on sells; for longs that's exit, for shorts entry)
    if cand.side == "long":
        fees_total = sec_fee(costs, exit_price * Decimal(qty)) + taf(costs, qty)
    else:
        fees_total = sec_fee(costs, entry_price * Decimal(qty)) + taf(costs, qty)

    # Slippage cost in dollars (entry + exit)
    slip = slippage_dollars(costs, qty, entry_price, costs.slippage_ticks_entry)
    slip += slippage_dollars(costs, qty, exit_price, costs.slippage_ticks_exit)
    slip += 2 * sps * Decimal(qty)

    # P&L
    if cand.side == "long":
        gross_pnl = (exit_price - entry_price) * Decimal(qty)
    else:
        gross_pnl = (entry_price - exit_price) * Decimal(qty)

    net_pnl = gross_pnl - total_comm - fees_total

    r_mult = realized_r_multiple(net_pnl, entry_price, actual_stop, qty)

    trade = TradeRecord(
        date=pd.d.isoformat(),
        symbol=cand.symbol,
        side=cand.side,
        rvol=str(cand.rvol),
        rvol_rank=cand.rvol_rank,
        atr14=str(cand.atr14),
        or_open=str(cand.or_open),
        or_high=str(cand.or_high),
        or_low=str(cand.or_low),
        or_volume=cand.or_volume,
        signal_time=pd.or_fin_ts,
        entry_time=entry_ts,
        entry_price=str(entry_price),
        qty=qty,
        stop_initial=str(actual_stop),
        target=str(target) if target else "",
        exit_time=xf.exit_ts,
        exit_price=str(exit_price),
        exit_reason=xf.exit_reason,
        gross_pnl=str(gross_pnl),
        commission=str(total_comm),
        fees=str(fees_total),
        slippage_cost=str(slip),
        net_pnl=str(net_pnl),
        r_multiple=str(round(r_mult, 4)),
        binding_constraint=sizing.binding,
        same_bar_ambiguity=xf.same_bar_ambiguity,
        equity_before=str(pd.equity_before),
    )
    return trade, net_pnl, gross_pnl


@dataclass
class _PaperEntry:
    """A candidate whose resting stop entry triggered (sizing happens at entry time)."""

    rank: int
    cand: Any
    sym_bars: list[dict]  # type: ignore[type-arg]
    entry_bars: list[dict]  # type: ignore[type-arg]
    entry_ts: str
    entry_price: Decimal


@dataclass
class _OpenPaperPosition:
    exit_ts: str
    sym: str
    risk: Decimal
    notional: Decimal
    net_pnl: Decimal
    gross_pnl: Decimal


def _paper_entry(
    pd: _PaperDay, rank: int, cand: Any, all_bars: list[dict],  # type: ignore[type-arg]
) -> _PaperEntry | None:
    """Where the resting stop at the OR boundary would fill, independent of sizing."""
    from backtest.fills import try_stop_entry  # noqa: PLC0415

    params, costs = pd.config.params, pd.config.costs
    sym_bars = _bars_for_symbol(all_bars, cand.symbol)
    entry_bars = [b for b in sym_bars if b["ts"] >= pd.or_fin_ts]
    ef = try_stop_entry(
        bars=entry_bars,
        side=cand.side,
        or_high=cand.or_high,
        or_low=cand.or_low,
        slippage_ticks=costs.slippage_ticks_entry,
        slippage_bps=costs.slippage_bps_extra,
        entry_cutoff_ts=pd.cutoff_ts,
        dead_zone=params.dead_zone,
    )
    if not ef.filled or ef.price is None or ef.bar_ts is None:
        pd.reject(cand.symbol, pd.or_fin_ts, ef.rejection_reason or "NO_TRIGGER")
        return None
    return _PaperEntry(rank, cand, sym_bars, entry_bars, ef.bar_ts, ef.price)


def _paper_trade(
    pd: _PaperDay, pe: _PaperEntry, book: _PaperBook,
) -> tuple[TradeRecord, _OpenPaperPosition] | None:
    """Size at entry time against the open book, then exit and cost one position.

    Returns (trade, open position to release at its exit), or None after a rejection.
    The book is charged here; ``_release_closed`` gives it back once the exit has passed.
    """
    from backtest.fills import try_exit  # noqa: PLC0415

    params, costs = pd.config.params, pd.config.costs
    cand, sym = pe.cand, pe.cand.symbol
    sized = _paper_size(pd, cand, book)
    if sized is None:
        return None
    sizing, qty, stop_price = sized

    sps = getattr(costs, "slippage_per_share", Decimal("0")) or Decimal("0")
    entry_price = pe.entry_price
    if sps:
        entry_price = entry_price + sps if cand.side == "long" else entry_price - sps
    entry_ts = pe.entry_ts

    # Recompute stop from actual fill (or_low mode: stop is fixed, not fill-relative)
    try:
        if params.stop_mode == "or_low":
            actual_stop = stop_price
        else:
            actual_stop = atr_fraction_stop(
                entry_price, cand.atr14, cand.side, params.stop_atr_fraction
            )
    except (ValueError, TypeError, ArithmeticError):
        actual_stop = stop_price

    target: Decimal | None = None
    if params.profit_target_r is not None:
        target = entry_price + params.profit_target_r * (entry_price - actual_stop)

    notional = entry_price * Decimal(qty)
    risk = sizing.rshare * Decimal(qty)
    book.open_risk_usd += risk
    book.gross_used_usd += notional
    book.sym_used_usd[sym] = book.sym_used_usd.get(sym, Decimal("0")) + notional
    book.cash_free -= notional

    _fallback_bar = {
        "ts": entry_ts, "open": entry_price,
        "high": entry_price, "low": entry_price, "close": entry_price,
    }
    entry_bar_obj = next(
        (b for b in pe.entry_bars if b["ts"] == entry_ts),
        pe.entry_bars[-1] if pe.entry_bars else _fallback_bar,
    )
    xf = try_exit(
        bars=_bars_after_ts(pe.sym_bars, entry_ts),
        side=cand.side,
        entry_bar_ts=entry_ts,
        entry_bar=entry_bar_obj,
        entry_price=entry_price,
        stop=actual_stop,
        target=target,
        breakeven_at_r=params.breakeven_at_r,
        eod_ts=pd.eod_bar_ts,
        eod_exit_at_close=pd.eod_at_close,
        slippage_ticks_exit=costs.slippage_ticks_exit,
        slippage_bps=costs.slippage_bps_extra,
    )
    trade, net_pnl, gross_pnl = _paper_trade_record(
        pd, cand, entry_ts=entry_ts, entry_price=entry_price, qty=qty,
        actual_stop=actual_stop, target=target, xf=xf, sizing=sizing, sps=sps,
    )
    return trade, _OpenPaperPosition(str(xf.exit_ts), sym, risk, notional, net_pnl, gross_pnl)


def _release_closed(
    book: _PaperBook, open_pos: list[_OpenPaperPosition], before_ts: str | None,
) -> list[_OpenPaperPosition]:
    """Give back risk/notional and realise P&L of positions that exited before ``before_ts``.

    A position exiting in the same bar as a new entry is still open (intra-bar order is
    unknown), so concurrent caps and the loss limit never use a same-bar outcome.
    """
    still_open = []
    for op in open_pos:
        if before_ts is not None and op.exit_ts >= before_ts:
            still_open.append(op)
            continue
        book.open_risk_usd -= op.risk
        book.gross_used_usd -= op.notional
        book.sym_used_usd[op.sym] -= op.notional
        book.cash_free += op.notional + op.gross_pnl
        book.day_pnl += op.net_pnl
    return still_open


def _run_day_paper(
    *, config: Any, d: date, candidates: list[Any],
    all_bars: list[dict],  # type: ignore[type-arg]
    size_eq: Decimal, equity: Decimal, bear_regime: bool, day_result: DayResult,
    reject: Callable[[str, str, str], None], write_trade: Callable[[TradeRecord], None],
) -> Decimal:
    """One paper-mode session: resting stop entries processed in the order they trigger.

    Every candidate's trigger is found first; entries are then taken in time order (rank
    breaks ties). At each entry, positions that already exited are released, the daily
    loss limit sees only P&L realised before that moment, and sizing sees the risk and
    notional actually open. (Simulating candidates one after another in rank order let
    20 positions overlap without the portfolio-risk cap, and let the loss limit act on
    losses that had not happened yet.)
    """
    params = config.params
    eod_bar_ts, eod_at_close = _eod_ts(d, params.eod_exit_min_before_close)
    pd = _PaperDay(
        config=config, d=d, or_fin_ts=_or_finalization_ts(d), eod_bar_ts=eod_bar_ts,
        eod_at_close=eod_at_close,
        cutoff_ts=_entry_cutoff_ts(d, params.entry_cutoff_min_before_close),
        size_eq=size_eq, bear_regime=bear_regime, equity_before=day_result.equity_start,
        reject=reject,
    )
    book = _PaperBook(cash_free=size_eq)  # simplification: full equity available as cash
    entries = [pe for i, c in enumerate(candidates)
               if (pe := _paper_entry(pd, i, c, all_bars)) is not None]
    entries.sort(key=lambda pe: (pe.entry_ts, pe.rank))

    open_pos: list[_OpenPaperPosition] = []
    for pe in entries:
        open_pos = _release_closed(book, open_pos, pe.entry_ts)
        if (
            params.daily_loss_limit_usd is not None
            and book.day_pnl <= -params.daily_loss_limit_usd
        ):
            reject(pe.cand.symbol, pe.entry_ts, "DAILY_LOSS_LIMIT")
            continue
        result = _paper_trade(pd, pe, book)
        if result is None:
            continue
        trade, op = result
        open_pos.append(op)
        equity += op.net_pnl
        day_result.equity_end = equity
        day_result.trades.append(trade)
        write_trade(trade)
    _release_closed(book, open_pos, None)

    day_result.equity_end = equity
    return equity


@dataclass
class _RunState:
    """Running state of ``run_backtest`` across sessions."""

    equity: Decimal
    spy_daily: list[tuple[date, float]]
    vixy_daily: list[tuple[date, float]]
    diagnostics: Any = None
    missing_bar_candidates: int = 0


def _make_reject(
    rw: csv.DictWriter, d: date, day_result: DayResult,  # type: ignore[type-arg]
) -> Callable[[str, str, str], None]:
    """Rejection sink for session d: the day's list and rejections.csv."""

    def _reject(sym: str, ts: str, reason: str) -> None:
        rec = RejectionRecord(d.isoformat(), sym, ts, reason)
        day_result.rejections.append(rec)
        rw.writerow({
            "date": rec.date, "symbol": rec.symbol,
            "time": rec.time, "reason": rec.reason,
        })

    return _reject


def _run_day_production_logged(
    *, config: Any, d: date, candidates: list[Any],
    all_bars: list[dict],  # type: ignore[type-arg]
    size_eq: Decimal, bear_regime: bool, state: _RunState, day_result: DayResult,
    reject: Callable[[str, str, str], None], tw: csv.DictWriter,  # type: ignore[type-arg]
) -> None:
    """Production-mode session: run it, write its trades and fold them into the run."""
    from backtest.live_entry import spy_regime, vix_stress  # noqa: PLC0415

    params = config.params
    assert state.diagnostics is not None
    spy_prior, _ = spy_regime(state.spy_daily, d)
    trades, counters, n_missing = _run_day_production(
        config=config, d=d, candidates=candidates, all_bars=all_bars,
        equity_start=size_eq, bear_regime=bear_regime,
        vix_stress_flag=(
            params.vix_stress_reduction and vix_stress(state.vixy_daily, d)
        ),
        spy_prior_close=(
            Decimal(str(spy_prior)) if spy_prior is not None else None
        ),
        reject=reject,
    )
    state.diagnostics.add(counters)
    state.missing_bar_candidates += n_missing
    for trade in trades:
        tw.writerow({f: getattr(trade, f) for f in _TRADE_FIELDS})
        state.equity += Decimal(trade.net_pnl)
    day_result.trades.extend(trades)
    day_result.equity_end = state.equity


def _backtest_day(
    *, config: Any, d: date, state: _RunState,
    candidate_fn: Callable[[date, Any], list[Any]],
    tw: csv.DictWriter, rw: csv.DictWriter,  # type: ignore[type-arg]
) -> DayResult:
    """Simulate one session under its (possibly playbook) config; returns its DayResult."""
    params = config.params
    equity = state.equity
    day_result = DayResult(date=d.isoformat(), equity_start=equity, equity_end=equity)
    # sizing equity: the running equity (compounding) or, with compounding off, the
    # fixed initial equity every session (experiments pin it to the live account
    # equity — live sizes today's trades from today's account, not from a
    # simulated 2016-2023 equity path). Intraday P&L still feeds the live book.
    size_eq = equity if config.compounding else config.initial_equity

    # Macro blackout: skip FOMC/CPI/NFP release days entirely
    if params.macro_blackout:
        # live rule (app.orb_utilities.is_macro_blackout_day) + cited 2016-23 dates
        from backtest.macro_calendar import macro_blackout_event  # noqa: PLC0415
        _event = macro_blackout_event(d)
        if _event:
            logger.debug("backtest skip %s: %s", d, _event)
            return day_result

    bear_regime = False
    if params.bear_regime_reduction:
        from backtest.live_entry import spy_regime  # noqa: PLC0415
        bear_regime = spy_regime(state.spy_daily, d)[1]

    candidates = candidate_fn(d, params)
    if not candidates:
        return day_result

    all_bars = _load_minute_bars(d)
    reject = _make_reject(rw, d, day_result)

    if not all_bars:
        fin_ts = _or_finalization_ts(d)
        for c in candidates:
            reject(c.symbol, fin_ts, "MISSING_BARS")
        state.missing_bar_candidates += len(candidates)
        return day_result

    if params.entry_mode == "production_confirm_limit":
        _run_day_production_logged(
            config=config, d=d, candidates=candidates, all_bars=all_bars, size_eq=size_eq,
            bear_regime=bear_regime, state=state, day_result=day_result, reject=reject,
            tw=tw,
        )
        return day_result

    state.equity = _run_day_paper(
        config=config, d=d, candidates=candidates, all_bars=all_bars, size_eq=size_eq,
        equity=equity, bear_regime=bear_regime, day_result=day_result, reject=reject,
        write_trade=lambda trade: tw.writerow({f: getattr(trade, f) for f in _TRADE_FIELDS}),
    )
    return day_result


def _write_entry_diagnostics(
    output_dir: Path, state: _RunState, params: Any
) -> None:
    import json  # noqa: PLC0415
    diag = dict(vars(state.diagnostics))
    diag["missing_bar_candidates"] = state.missing_bar_candidates
    diag["ambiguity_mode"] = getattr(params, "ambiguity_mode", "conservative")
    diag["label"] = LABEL
    (output_dir / "entry_diagnostics.json").write_text(
        json.dumps(diag, indent=2, sort_keys=True), encoding="utf-8"
    )
    logger.info("entry diagnostics: %s", diag)


def run_backtest(
    config: RunConfig,  # type: ignore[name-defined]  # noqa: F821
    output_dir: Path,
    candidate_fn: Callable[[date, Any], list[Any]] | None = None,
) -> list[DayResult]:
    """Run the full backtest over config.start..config.end.

    ``candidate_fn(d, params)`` overrides candidate selection (backtest variants,
    see backtest/variants.py); default is ``universe.build_candidates``.

    Writes trades.csv and rejections.csv to output_dir incrementally.
    Returns list of DayResult (one per trading day).
    All results are BAR_MODELED.
    """
    from backtest.calendar import trading_days  # noqa: PLC0415
    from backtest.universe import build_candidates  # noqa: PLC0415

    output_dir.mkdir(parents=True, exist_ok=True)
    base_config = config
    params = config.params

    days = trading_days(config.start, config.end)
    if not days:
        return []

    # Regime playbook: per-session params on the sessions its condition holds
    playbook_flags = _playbook_flags(config, days) if config.playbook_when else {}

    # Initialize CSV writers
    trades_path = output_dir / "trades.csv"
    rej_path = output_dir / "rejections.csv"

    with open(trades_path, "w", newline="") as tf, open(rej_path, "w", newline="") as rf:
        tw = csv.DictWriter(tf, fieldnames=_TRADE_FIELDS)
        tw.writeheader()
        rw = csv.DictWriter(rf, fieldnames=_REJECTION_FIELDS)
        rw.writeheader()

        # Point-in-time regime inputs from cached daily bars (dates < d), computed the way
        # live computes them before each session (app/orb_session.py:_check_spy_regime).
        state = _RunState(
            equity=config.initial_equity,
            spy_daily=_daily_closes("SPY", config.start, config.end) if (
                params.bear_regime_reduction or params.rs_filter
            ) else [],
            vixy_daily=(
                _daily_closes("VIXY", config.start, config.end)
                if params.vix_stress_reduction else []
            ),
        )
        all_results: list[DayResult] = []

        if params.entry_mode == "production_confirm_limit":
            from backtest.live_entry import DayCounters  # noqa: PLC0415
            state.diagnostics = DayCounters()

        for d in days:
            # per-session parameters: the playbook's values on its regime sessions
            config = _session_config(base_config, playbook_flags, d)
            params = config.params
            all_results.append(_backtest_day(
                config=config, d=d, state=state,
                candidate_fn=candidate_fn or build_candidates, tw=tw, rw=rw,
            ))

    if state.diagnostics is not None:
        # params: the last session's (as before the split — a playbook session's values)
        _write_entry_diagnostics(output_dir, state, params)

    # Fidelity suite (alt-data F-0002): a run whose own output shows an engine-defect
    # fingerprint is invalid. Written next to trades.csv; consumers must check it.
    from backtest import fidelity  # noqa: PLC0415
    report = fidelity.check_run(base_config, all_results)
    fidelity.write_report(report, output_dir)
    if not report.passed:
        logger.error("fidelity_failed run=%s violations=%s", base_config.name, report.violations)

    logger.info(
        "Backtest complete: %d days, %d trades, final equity=%s [%s]",
        len(all_results),
        sum(len(dr.trades) for dr in all_results),
        state.equity,
        LABEL,
    )
    return all_results
