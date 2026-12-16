"""Day-by-day event-driven backtest engine.

Spec §5. Processes one trading day at a time. No overnight positions.
All fills use 1-minute bars. Trade log is deterministic (same data + config → same CSV).

Results are labelled BAR_MODELED throughout.
"""

from __future__ import annotations

import csv
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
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
]
_REJECTION_FIELDS = ["date", "symbol", "time", "reason"]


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
    from datetime import datetime  # noqa: PLC0415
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

        # SPY SMA200 state for bear-regime detection
        _spy_sma_cache: dict[date, bool] = {}

        def _is_bear_regime(d: date) -> bool:
            if not params.bear_regime_reduction:
                return False
            if d in _spy_sma_cache:
                return _spy_sma_cache[d]
            from backtest.cache import DATA_ROOT, read_parquet  # noqa: PLC0415
            try:
                for yr in range(d.year - 1, d.year + 1):
                    p = DATA_ROOT / "prefilter" / f"{yr}.parquet"
                    if p.exists():
                        df = read_parquet(p)
                        spy = df[(df["symbol"] == "SPY") & (df["date"] == d.isoformat())]
                        if not spy.empty:
                            pc = float(spy.iloc[0].get("prior_close", 0) or 0)
                            sma = float(spy.iloc[0].get("sma200", 0) or 0)
                            if sma > 0:
                                _spy_sma_cache[d] = pc < sma
                                return _spy_sma_cache[d]
            except Exception:
                pass
            _spy_sma_cache[d] = False
            return False

        for d in days:
            day_result = DayResult(date=d.isoformat(), equity_start=equity, equity_end=equity)

            # Macro blackout: skip FOMC/CPI/NFP release days entirely
            if params.macro_blackout:
                from app.orb_utilities import is_macro_blackout_day  # noqa: PLC0415
                _event = is_macro_blackout_day(d)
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

                # Paper mode: stop entry
                if params.entry_mode == "stop_at_or":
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
                else:
                    # production_confirm_limit not fully modelled here; treat as stop_at_or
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

    logger.info(
        "Backtest complete: %d days, %d trades, final equity=%s [%s]",
        len(all_results),
        sum(len(dr.trades) for dr in all_results),
        equity,
        LABEL,
    )
    return all_results
