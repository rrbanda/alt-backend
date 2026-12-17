"""Day-by-day event-driven backtest engine.

Spec §5. Processes one trading day at a time. No overnight positions.
All fills use 1-minute bars. Trade log is deterministic (same data + config → same CSV).

Results are labelled BAR_MODELED throughout.
"""

from __future__ import annotations

import csv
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
        logger.warning("Failed to load minute bars for %s: %s", d, exc)
        return []


def _bars_for_symbol(all_bars: list[dict], symbol: str) -> list[dict]:  # type: ignore[type-arg]
    return [b for b in all_bars if b["symbol"] == symbol]


def _bars_after_ts(bars: list[dict], ts: str) -> list[dict]:  # type: ignore[type-arg]
    """Return bars with ts > given ts (strictly after)."""
    return [b for b in bars if b["ts"] > ts]


def _bars_from_ts(bars: list[dict], ts: str) -> list[dict]:  # type: ignore[type-arg]
    """Return bars with ts >= given ts."""
    return [b for b in bars if b["ts"] >= ts]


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
    for yr in range(start.year - 1, end.year + 1):
        p = DATA_ROOT / "daily" / f"{yr}.parquet"
        if not p.exists():
            continue
        try:
            df = pd.read_parquet(p, engine="pyarrow", filters=[("symbol", "==", symbol)])
        except Exception as exc:
            logger.warning("daily closes %s %d unreadable: %s", symbol, yr, exc)
            continue
        for dd, c in zip(df["date"], df["close"], strict=True):
            out.append((date.fromisoformat(str(dd)[:10]), float(c)))
    out.sort()
    return out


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

    from app.orb_entry import compute_entry_size  # noqa: PLC0415
    from app.research.alt_orb import (  # noqa: PLC0415
        entry_limit_price,
        stop_at_or_low,
        stop_reference_price,
    )
    from backtest.calendar import session_times  # noqa: PLC0415
    from backtest.costs import (  # noqa: PLC0415
        entry_commission,
        exit_costs_total,
        sec_fee,
        slippage_dollars,
        taf,
    )
    from backtest.fills import try_exit  # noqa: PLC0415
    from backtest.live_entry import (  # noqa: PLC0415
        DayContext,
        EntryCandidate,
        EntryFillEvent,
        SizingDecision,
        parse_ts,
        simulate_entries,
    )
    from backtest.sizing import allocate_params  # noqa: PLC0415

    params = config.params
    costs = config.costs
    et = ZoneInfo("America/New_York")
    _, close_dt = session_times(d)
    first_bar = datetime(d.year, d.month, d.day, 9, 35, tzinfo=et)
    finalized_at = datetime(d.year, d.month, d.day, 9, 35, 30, tzinfo=et)
    cutoff = close_dt - timedelta(minutes=params.entry_cutoff_min_before_close)
    eod_bar_ts, eod_at_close = _eod_ts(d, params.eod_exit_min_before_close)
    sps = getattr(costs, "slippage_per_share", Decimal("0")) or Decimal("0")

    by_sym: dict[str, list[dict]] = {}  # type: ignore[type-arg]
    for b in all_bars:
        by_sym.setdefault(b["symbol"], []).append(b)
    spy_bars = {parse_ts(b["ts"]): b for b in by_sym.get("SPY", [])}

    ecands: list[EntryCandidate] = []
    n_missing = 0
    fin_iso = finalized_at.astimezone(ZoneInfo("UTC")).isoformat()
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

    mark_index = {sym: build_mark_index(bars) for sym, bars in by_sym.items()}

    def _mark(sym: str, t: datetime, fallback: Decimal) -> Decimal:
        return mark_at(mark_index.get(sym), t, fallback)

    # live book: orders (unfilled) and positions (filled), all non-terminal until exit
    orders: dict[str, dict[str, Any]] = {}
    positions: list[dict[str, Any]] = []
    trades: list[TradeRecord] = []

    def _book(t: datetime) -> dict[str, Any]:
        live_pos = [p for p in positions if t <= p["exit_dt"]]
        realized = sum((p["net_pnl"] for p in positions if t > p["exit_dt"]), Decimal("0"))
        held = sum((p["fill"] * p["qty"] for p in live_pos), Decimal("0"))
        mtm = sum((_mark(p["sym"], t, p["fill"]) * p["qty"] for p in live_pos), Decimal("0"))
        unreal = mtm - held
        cash = equity_start + realized - held
        reserved = sum((o["worst"] * o["qty"] for o in orders.values()), Decimal("0"))
        planned = [(p["sym"], p["worst"], p["qty"], p["risk"]) for p in live_pos] + [
            (s, o["worst"], o["qty"], o["risk"]) for s, o in orders.items()
        ]
        return {
            "equity": cash + mtm, "cash_free": max(Decimal("0"), cash - reserved),
            "planned": planned, "session_pnl": realized + unreal,
        }

    def sizer(c: EntryCandidate, t: datetime, worst: Decimal, stop: Decimal) -> SizingDecision:
        book = _book(t)
        if (
            params.daily_loss_limit_usd is not None
            and book["session_pnl"] <= -abs(params.daily_loss_limit_usd)
        ):
            return SizingDecision(0, Decimal("0"), "DAILY_LOSS_LIMIT_REACHED")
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
        base_risk = (worst - stop) * sz.quantity  # orb_entry._compute_entry_allocation
        es = compute_entry_size(
            base_qty=sz.quantity, base_planned_risk=base_risk,
            risk_budget=params.risk_per_trade * book["equity"],
            gate_active=False, intel_tier="unranked",
            spy_below_sma200=bear_regime, vix_stress=vix_stress_flag,
            agi_direction_multiplier=1.0, agi_tail_multiplier=1.0,
            predicted_return_pct=None, intel_model_tier="",
            open_positions=n_open, max_open_positions=params.max_open_positions or 0,
            min_quantity=params.min_quantity,
        )
        if es.rejection_reason is not None:
            return SizingDecision(0, Decimal("0"), es.rejection_reason, sz)
        return SizingDecision(es.quantity, es.planned_risk, None, sz)

    def on_order(c: EntryCandidate, t: datetime, worst: Decimal, qty: int,
                 risk: Decimal) -> None:
        orders[c.symbol] = {"worst": worst, "qty": qty, "risk": risk}

    def on_cancel(c: EntryCandidate, t: datetime) -> None:
        orders.pop(c.symbol, None)

    def on_reject(sym: str, t: datetime, reason: str) -> None:
        reject(sym, t.astimezone(ZoneInfo("UTC")).isoformat(), reason)

    def on_fill(ev: EntryFillEvent) -> None:
        c = ev.cand
        cand = c.payload
        orders.pop(c.symbol, None)
        qty = ev.quantity
        entry_price = ev.fill_price + sps
        entry_bar = ev.fill_bar
        entry_ts = str(entry_bar["ts"])
        assert c.stop_reference is not None
        stop = c.stop_reference  # OTO stop leg at the planned stop (orb_entry.py:574)
        target: Decimal | None = None
        if params.profit_target_r is not None:
            target = entry_price + params.profit_target_r * (entry_price - stop)
        exit_bars = [b for b in by_sym[c.symbol] if parse_ts(b["ts"]) > parse_ts(entry_ts)]
        xf = try_exit(
            bars=exit_bars, side="long", entry_bar_ts=entry_ts, entry_bar=entry_bar,
            entry_price=entry_price, stop=stop, target=target,
            breakeven_at_r=params.breakeven_at_r, eod_ts=eod_bar_ts,
            eod_exit_at_close=eod_at_close, slippage_ticks_exit=costs.slippage_ticks_exit,
            slippage_bps=costs.slippage_bps_extra,
        )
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
        rshare = ev.sizing_info.rshare if ev.sizing_info is not None else Decimal("0")
        r_mult = float(net_pnl) / (float(rshare) * qty) if rshare > 0 and qty > 0 else 0.0
        exit_dt = parse_ts(xf.exit_ts)
        positions.append({
            "sym": c.symbol, "worst": ev.worst_entry, "qty": qty, "risk": ev.planned_risk,
            "fill": entry_price, "exit_dt": exit_dt, "net_pnl": net_pnl,
        })
        trades.append(TradeRecord(
            date=d.isoformat(), symbol=c.symbol, side="long", rvol=str(cand.rvol),
            rvol_rank=cand.rvol_rank, atr14=str(cand.atr14), or_open=str(cand.or_open),
            or_high=str(cand.or_high), or_low=str(cand.or_low), or_volume=cand.or_volume,
            signal_time=ev.signal_ts.astimezone(ZoneInfo("UTC")).isoformat(),
            entry_time=entry_ts, entry_price=str(entry_price), qty=qty,
            stop_initial=str(stop), target=str(target) if target else "",
            exit_time=xf.exit_ts, exit_price=str(exit_price), exit_reason=xf.exit_reason,
            gross_pnl=str(gross_pnl), commission=str(total_comm), fees=str(fees_total),
            slippage_cost=str(slip), net_pnl=str(net_pnl), r_multiple=str(round(r_mult, 4)),
            binding_constraint=ev.sizing_info.binding if ev.sizing_info is not None else "",
            same_bar_ambiguity=xf.same_bar_ambiguity, equity_before=str(equity_start),
            entry_type=ev.entry_type, entry_ambiguity=ev.confirm_ambiguous,
        ))

    def _mkt_slip(price: Decimal) -> Decimal:
        tick = Decimal("0.01") if price >= Decimal("1") else Decimal("0.0001")
        adj: Decimal = tick * costs.slippage_ticks_entry
        if costs.slippage_bps_extra > 0:
            adj += costs.slippage_bps_extra * Decimal("0.0001") * price
        return adj

    ctx = DayContext(
        session_close=close_dt, finalized_at=finalized_at, entry_cutoff=cutoff,
        first_bar=first_bar, spy_prior_close=spy_prior_close, rs_filter=params.rs_filter,
        rs_tolerance=params.rs_tolerance, entry_ttl_seconds=params.entry_ttl_seconds,
        retest_ttl_seconds=params.retest_ttl_seconds, confirm_seconds=params.confirm_seconds,
        ambiguity_mode=getattr(params, "ambiguity_mode", "conservative"),
        market_slippage=_mkt_slip,
    )
    counters = simulate_entries(ecands, by_sym, spy_bars, ctx, sizer, on_order, on_cancel,
                                on_fill, on_reject)
    trades.sort(key=lambda tr: (parse_ts(tr.entry_time), tr.rvol_rank))
    return trades, counters, n_missing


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
    from backtest.costs import (  # noqa: PLC0415
        entry_commission,
        exit_costs_total,
        slippage_dollars,
    )
    from backtest.fills import try_exit, try_stop_entry  # noqa: PLC0415
    from backtest.sizing import allocate_params  # noqa: PLC0415
    from backtest.universe import build_candidates  # noqa: PLC0415

    output_dir.mkdir(parents=True, exist_ok=True)
    params = config.params
    costs = config.costs

    days = trading_days(config.start, config.end)
    if not days:
        return []

    # Initialize CSV writers
    trades_path = output_dir / "trades.csv"
    rej_path = output_dir / "rejections.csv"

    with open(trades_path, "w", newline="") as tf, open(rej_path, "w", newline="") as rf:
        tw = csv.DictWriter(tf, fieldnames=_TRADE_FIELDS)
        tw.writeheader()
        rw = csv.DictWriter(rf, fieldnames=_REJECTION_FIELDS)
        rw.writeheader()

        equity = config.initial_equity
        all_results: list[DayResult] = []

        # Point-in-time regime inputs from cached daily bars (dates < d), computed the way
        # live computes them before each session (app/orb_session.py:_check_spy_regime).
        _spy_daily = _daily_closes("SPY", config.start, config.end) if (
            params.bear_regime_reduction or params.rs_filter
        ) else []
        _vixy_daily = (
            _daily_closes("VIXY", config.start, config.end) if params.vix_stress_reduction else []
        )

        def _is_bear_regime(d: date) -> bool:
            if not params.bear_regime_reduction:
                return False
            from backtest.live_entry import spy_regime  # noqa: PLC0415
            return spy_regime(_spy_daily, d)[1]

        diagnostics = None
        if params.entry_mode == "production_confirm_limit":
            from backtest.live_entry import DayCounters  # noqa: PLC0415
            diagnostics = DayCounters()
        missing_bar_candidates = 0

        for d in days:
            day_result = DayResult(date=d.isoformat(), equity_start=equity, equity_end=equity)

            # Macro blackout: skip FOMC/CPI/NFP release days entirely
            if params.macro_blackout:
                # live rule (app.orb_utilities.is_macro_blackout_day) + cited 2016-23 dates
                from backtest.macro_calendar import macro_blackout_event  # noqa: PLC0415
                _event = macro_blackout_event(d)
                if _event:
                    logger.debug("backtest skip %s: %s", d, _event)
                    all_results.append(day_result)
                    continue

            bear_regime = _is_bear_regime(d)

            # Portfolio state for this day
            open_risk_usd = Decimal("0")
            gross_used_usd = Decimal("0")
            sym_used_usd: dict[str, Decimal] = {}
            # cash_free: for paper mode (max_leverage > 1) we don't track cash tightly
            cash_free = equity  # simplification: full equity available as cash

            candidates = (candidate_fn or build_candidates)(d, params)
            if not candidates:
                all_results.append(day_result)
                continue

            all_bars = _load_minute_bars(d)

            def _reject(sym: str, ts: str, reason: str) -> None:
                rec = RejectionRecord(d.isoformat(), sym, ts, reason)
                day_result.rejections.append(rec)
                rw.writerow({
                    "date": rec.date, "symbol": rec.symbol,
                    "time": rec.time, "reason": rec.reason,
                })

            if not all_bars:
                fin_ts = _or_finalization_ts(d)
                for c in candidates:
                    _reject(c.symbol, fin_ts, "MISSING_BARS")
                missing_bar_candidates += len(candidates)
                all_results.append(day_result)
                continue

            if params.entry_mode == "production_confirm_limit":
                assert diagnostics is not None
                from backtest.live_entry import spy_regime, vix_stress  # noqa: PLC0415
                spy_prior, _ = spy_regime(_spy_daily, d)
                trades, counters, n_missing = _run_day_production(
                    config=config, d=d, candidates=candidates, all_bars=all_bars,
                    equity_start=equity, bear_regime=bear_regime,
                    vix_stress_flag=(
                        params.vix_stress_reduction and vix_stress(_vixy_daily, d)
                    ),
                    spy_prior_close=(
                        Decimal(str(spy_prior)) if spy_prior is not None else None
                    ),
                    reject=_reject,
                )
                diagnostics.add(counters)
                missing_bar_candidates += n_missing
                for trade in trades:
                    tw.writerow({f: getattr(trade, f) for f in _TRADE_FIELDS})
                    equity += Decimal(trade.net_pnl)
                day_result.trades.extend(trades)
                day_result.equity_end = equity
                all_results.append(day_result)
                continue

            or_fin_ts = _or_finalization_ts(d)
            eod_bar_ts, eod_at_close = _eod_ts(d, params.eod_exit_min_before_close)
            cutoff_ts = _entry_cutoff_ts(d, params.entry_cutoff_min_before_close)

            day_pnl = Decimal("0")
            traded_symbols: set[str] = set()

            for cand in candidates:
                sym = cand.symbol

                # Daily loss limit gate
                if (
                    params.daily_loss_limit_usd is not None
                    and day_pnl <= -params.daily_loss_limit_usd
                ):
                    _reject(sym, or_fin_ts, "DAILY_LOSS_LIMIT")
                    continue

                sym_bars = _bars_for_symbol(all_bars, sym)
                # Only bars after OR finalization are used for entries
                entry_bars = [b for b in sym_bars if b["ts"] >= or_fin_ts]

                # Sizing (worst entry = or_high for long, or_low for short)
                worst_entry = cand.or_high if cand.side == "long" else cand.or_low
                try:
                    from app.research.alt_orb import (  # noqa: PLC0415
                        stop_at_or_low,
                        stop_reference_price,
                    )
                    if params.stop_mode == "or_low":
                        # stop at the OR boundary — natural ORB invalidation level
                        stop_price = (
                            stop_at_or_low(cand.or_low)
                            if cand.side == "long"
                            else stop_at_or_low(cand.or_high)
                        )
                    else:
                        stop_price = stop_reference_price(worst_entry, cand.atr14)
                except Exception:
                    _reject(sym, or_fin_ts, "STOP_CALC_ERROR")
                    continue

                sizing = allocate_params(
                    params=params,
                    equity=equity,
                    cash_free=cash_free,
                    open_risk_usd=open_risk_usd,
                    symbol_used_usd=sym_used_usd.get(sym, Decimal("0")),
                    gross_used_usd=gross_used_usd,
                    worst_entry_price=worst_entry,
                    stop_price=stop_price,
                    or_volume=cand.or_volume,
                )

                if sizing.quantity < 1:
                    _reject(sym, or_fin_ts, f"ZERO_QTY:{sizing.binding}")
                    continue

                qty = sizing.quantity

                # Bear-regime size reduction: SPY < SMA200 → half position size
                if bear_regime:
                    qty = max(0, qty // 2)

                # Minimum quantity gate
                if qty < params.min_quantity:
                    _reject(sym, or_fin_ts, f"BELOW_MIN_QTY:{qty}")
                    continue

                # Paper mode: resting stop at the OR boundary (production_confirm_limit is
                # handled by _run_day_production above)
                ef = try_stop_entry(
                    bars=entry_bars,
                    side=cand.side,
                    or_high=cand.or_high,
                    or_low=cand.or_low,
                    slippage_ticks=costs.slippage_ticks_entry,
                    slippage_bps=costs.slippage_bps_extra,
                    entry_cutoff_ts=cutoff_ts,
                    dead_zone=params.dead_zone,
                )

                if not ef.filled:
                    _reject(sym, or_fin_ts, ef.rejection_reason or "NO_TRIGGER")
                    continue

                entry_price = ef.price
                assert entry_price is not None
                sps = getattr(costs, "slippage_per_share", Decimal("0")) or Decimal("0")
                if sps:
                    entry_price = entry_price + sps if cand.side == "long" else entry_price - sps
                entry_ts = ef.bar_ts
                assert entry_ts is not None

                # Recompute stop from actual fill (or_low mode: stop is fixed, not fill-relative)
                try:
                    if params.stop_mode == "or_low":
                        actual_stop = stop_price  # already OR-low; fill doesn't change it
                    else:
                        actual_stop = stop_reference_price(entry_price, cand.atr14)
                except Exception:
                    actual_stop = stop_price

                # Target
                target: Decimal | None = None
                if params.profit_target_r is not None:
                    # paper mode: entry_fill + R * (entry_fill - stop)
                    target = entry_price + params.profit_target_r * (entry_price - actual_stop)

                # Update portfolio state
                notional = entry_price * Decimal(qty)
                open_risk_usd += sizing.rshare * Decimal(qty)
                gross_used_usd += notional
                sym_used_usd[sym] = sym_used_usd.get(sym, Decimal("0")) + notional
                cash_free -= notional
                traded_symbols.add(sym)

                # Find entry bar object for same-bar stop check
                _fallback_bar = {
                    "ts": entry_ts, "open": entry_price,
                    "high": entry_price, "low": entry_price, "close": entry_price,
                }
                entry_bar_obj = next(
                    (b for b in entry_bars if b["ts"] == entry_ts),
                    entry_bars[-1] if entry_bars else _fallback_bar,
                )

                # Exit simulation: bars strictly after entry bar
                exit_bars = _bars_after_ts(sym_bars, entry_ts)
                # Include SPY bars for reference but exits use sym_bars

                xf = try_exit(
                    bars=exit_bars,
                    side=cand.side,
                    entry_bar_ts=entry_ts,
                    entry_bar=entry_bar_obj,
                    entry_price=entry_price,
                    stop=actual_stop,
                    target=target,
                    breakeven_at_r=params.breakeven_at_r,
                    eod_ts=eod_bar_ts,
                    eod_exit_at_close=eod_at_close,
                    slippage_ticks_exit=costs.slippage_ticks_exit,
                    slippage_bps=costs.slippage_bps_extra,
                )

                exit_price = xf.exit_price
                if sps:
                    exit_price = exit_price - sps if cand.side == "long" else exit_price + sps

                # Costs
                entry_comm = entry_commission(costs, qty)
                ex_comm = exit_costs_total(costs, qty, exit_price)
                total_comm = entry_comm + ex_comm

                # Fees (SEC + TAF only on sells; for longs that's exit, for shorts entry)
                from backtest.costs import sec_fee, taf  # noqa: PLC0415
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

                # R-multiple (net pnl / (qty * rshare))
                rshare = sizing.rshare
                r_mult = float(net_pnl) / (float(rshare) * qty) if rshare > 0 and qty > 0 else 0.0

                # Update portfolio state post-exit
                open_risk_usd -= sizing.rshare * Decimal(qty)
                gross_used_usd -= notional
                sym_used_usd[sym] -= notional
                cash_free += notional + gross_pnl

                equity += net_pnl
                day_pnl += net_pnl
                day_result.equity_end = equity

                trade = TradeRecord(
                    date=d.isoformat(),
                    symbol=sym,
                    side=cand.side,
                    rvol=str(cand.rvol),
                    rvol_rank=cand.rvol_rank,
                    atr14=str(cand.atr14),
                    or_open=str(cand.or_open),
                    or_high=str(cand.or_high),
                    or_low=str(cand.or_low),
                    or_volume=cand.or_volume,
                    signal_time=or_fin_ts,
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
                    equity_before=str(day_result.equity_start),
                )
                day_result.trades.append(trade)
                tw.writerow({f: getattr(trade, f) for f in _TRADE_FIELDS})

            day_result.equity_end = equity
            all_results.append(day_result)

    if diagnostics is not None:
        import json  # noqa: PLC0415
        diag = dict(vars(diagnostics))
        diag["missing_bar_candidates"] = missing_bar_candidates
        diag["ambiguity_mode"] = getattr(params, "ambiguity_mode", "conservative")
        diag["label"] = LABEL
        (output_dir / "entry_diagnostics.json").write_text(
            json.dumps(diag, indent=2, sort_keys=True), encoding="utf-8"
        )
        logger.info("entry diagnostics: %s", diag)

    logger.info(
        "Backtest complete: %d days, %d trades, final equity=%s [%s]",
        len(all_results),
        sum(len(dr.trades) for dr in all_results),
        equity,
        LABEL,
    )
    return all_results
