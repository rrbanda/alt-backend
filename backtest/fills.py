"""Fill model for the bar-based backtest simulator.

All fills use 1-minute OHLCV bars. Bars are dicts with keys:
  ts: str (UTC ISO), open: Decimal, high: Decimal, low: Decimal, close: Decimal, volume: int

The bar labelled time t covers [t, t+1min). It is observable at t+1min.
So decisions use only bars with ts < current_time.

Bars are processed in ascending ts order. The entry bar is excluded from exit
simulation (exits start from the bar AFTER the entry bar), except for the same-bar
stop rule (spec §5.4): if the entry bar's range also hits the stop, that stop
is taken immediately (conservative).

Known ambiguity: when high and low of a bar both trigger stop and target, stop wins
(conservative). A counter tracks these occurrences.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


@dataclass
class EntryFill:
    filled: bool
    price: Decimal | None
    bar_ts: str | None
    rejection_reason: str | None


@dataclass
class ExitFill:
    exit_price: Decimal
    exit_ts: str
    exit_reason: str         # STOP | TARGET | BREAKEVEN | EOD | EOD_DATA_GAP
    same_bar_ambiguity: bool


def _to_dec(v: object) -> Decimal:
    return Decimal(str(v))


def _bar_et_time(ts: str) -> str:
    """Return HH:MM from a UTC ISO timestamp, converted to ET."""
    from datetime import datetime  # noqa: PLC0415
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    dt_et = dt.astimezone(ET)
    return dt_et.strftime("%H:%M")


def _in_dead_zone(bar_ts: str, dead_zone: tuple[str, str] | None) -> bool:
    """True if bar's ET open time falls inside [dead_zone[0], dead_zone[1])."""
    if dead_zone is None:
        return False
    t = _bar_et_time(bar_ts)
    return dead_zone[0] <= t < dead_zone[1]


def try_stop_entry(
    bars: list[dict],  # type: ignore[type-arg]
    side: str,         # "long" | "short"
    or_high: Decimal,
    or_low: Decimal,
    slippage_ticks: int = 1,
    slippage_bps: Decimal = Decimal("0"),
    entry_cutoff_ts: str | None = None,
    dead_zone: tuple[str, str] | None = None,
) -> EntryFill:
    """Paper mode: resting stop at or_high (long) / or_low (short).

    Long:
      trigger: bar.high >= or_high + tick  (tick = $0.01 for price >= $1)
      fill:    max(or_high, bar.open) + slippage_ticks * tick + bps
    Short:
      trigger: bar.low <= or_low - tick
      fill:    min(or_low, bar.open) - slippage_ticks * tick - bps
    """
    for bar in bars:
        ts = bar["ts"]
        if entry_cutoff_ts is not None and ts >= entry_cutoff_ts:
            return EntryFill(False, None, None, "ENTRY_CUTOFF")
        if _in_dead_zone(ts, dead_zone):
            continue

        h = _to_dec(bar["high"])
        lo = _to_dec(bar["low"])
        o = _to_dec(bar["open"])

        if side == "long":
            tick = Decimal("0.01") if or_high >= Decimal("1") else Decimal("0.0001")
            if h >= or_high + tick:
                raw = max(or_high, o)
                slippage_adj = tick * slippage_ticks
                if slippage_bps > 0:
                    slippage_adj += slippage_bps * Decimal("0.0001") * raw
                fill_price = raw + slippage_adj
                return EntryFill(True, fill_price, ts, None)
        else:
            tick = Decimal("0.01") if or_low >= Decimal("1") else Decimal("0.0001")
            if lo <= or_low - tick:
                raw = min(or_low, o)
                slippage_adj = tick * slippage_ticks
                if slippage_bps > 0:
                    slippage_adj += slippage_bps * Decimal("0.0001") * raw
                fill_price = raw - slippage_adj
                return EntryFill(True, fill_price, ts, None)

    return EntryFill(False, None, None, "NO_TRIGGER")


def try_limit_entry(
    bars: list[dict],  # type: ignore[type-arg]
    side: str,
    limit_price: Decimal,
    ttl_end_ts: str,
) -> EntryFill:
    """Production limit entry: fill on first bar with low <= limit (long).

    Fill price = min(limit_price, bar.open). No slippage on limit fills.
    Returns TTL_EXPIRED if no fill within TTL.
    Only for long side currently (production is long-only confirm mode).
    """
    for bar in bars:
        ts = bar["ts"]
        if ts >= ttl_end_ts:
            return EntryFill(False, None, None, "TTL_EXPIRED")
        lo = _to_dec(bar["low"])
        o = _to_dec(bar["open"])
        if side == "long" and lo <= limit_price:
            fill_price = min(limit_price, o)
            return EntryFill(True, fill_price, ts, None)
        if side == "short" and _to_dec(bar["high"]) >= limit_price:
            fill_price = max(limit_price, o)
            return EntryFill(True, fill_price, ts, None)

    return EntryFill(False, None, None, "TTL_EXPIRED")


def try_exit(
    bars: list[dict],  # type: ignore[type-arg]
    side: str,
    entry_bar_ts: str,
    entry_bar: dict,  # type: ignore[type-arg]
    entry_price: Decimal,
    stop: Decimal,
    target: Decimal | None,
    breakeven_at_r: Decimal | None,
    eod_ts: str,
    eod_exit_at_close: bool,
    slippage_ticks_exit: int = 1,
    slippage_bps: Decimal = Decimal("0"),
) -> ExitFill:
    """Simulate exit: stop, target, breakeven, or EOD — whichever comes first.

    Same-bar rule (conservative): if the entry bar's range also reaches the stop
    (long: bar.low <= stop), exit at stop immediately.

    Stop wins when stop and target both trigger in the same bar.
    """
    tick = Decimal("0.01") if entry_price >= Decimal("1") else Decimal("0.0001")

    def _slippage_adj(price: Decimal, is_adverse: bool) -> Decimal:
        adj = tick * slippage_ticks_exit
        if slippage_bps > 0:
            adj += slippage_bps * Decimal("0.0001") * price
        return adj if is_adverse else Decimal("0")

    # Same-bar rule: check the entry bar itself for a stop hit
    entry_lo = _to_dec(entry_bar["low"])
    entry_hi = _to_dec(entry_bar["high"])
    if side == "long" and entry_lo <= stop:
        adj = _slippage_adj(stop, True)
        fill = min(stop, _to_dec(entry_bar["open"])) - adj
        return ExitFill(fill, entry_bar_ts, "STOP", False)
    if side == "short" and entry_hi >= stop:
        adj = _slippage_adj(stop, True)
        fill = max(stop, _to_dec(entry_bar["open"])) + adj
        return ExitFill(fill, entry_bar_ts, "STOP", False)

    current_stop = stop
    breakeven_triggered = False

    for bar in bars:
        ts = bar["ts"]
        h = _to_dec(bar["high"])
        lo = _to_dec(bar["low"])
        o = _to_dec(bar["open"])

        # EOD check: if this bar IS the EOD bar or beyond
        if eod_exit_at_close:
            # Exit at close of last bar before EOD (handled below after loop)
            pass
        else:
            # Exit at open of the bar labelled eod_ts
            if ts >= eod_ts:
                adj = _slippage_adj(o, True)
                if side == "long":
                    fill = o - adj
                else:
                    fill = o + adj
                return ExitFill(fill, ts, "EOD", False)

        # Breakeven update: if previous bar triggered breakeven, current_stop is now entry
        if breakeven_at_r is not None and not breakeven_triggered:
            if side == "long":
                be_trigger = entry_price + breakeven_at_r * (entry_price - stop)
                if h >= be_trigger:
                    current_stop = tick_round_down_simple(entry_price, tick)
                    breakeven_triggered = True
            else:
                be_trigger = entry_price - breakeven_at_r * (stop - entry_price)
                if lo <= be_trigger:
                    current_stop = tick_round_down_simple(entry_price, tick)
                    breakeven_triggered = True

        # Stop check
        stop_hit = (side == "long" and lo <= current_stop) or (
            side == "short" and h >= current_stop
        )
        # Target check
        target_hit = target is not None and (
            (side == "long" and h >= target) or (side == "short" and lo <= target)
        )

        if stop_hit and target_hit:
            # Same bar: stop wins (conservative)
            adj = _slippage_adj(current_stop, True)
            if side == "long":
                fill = min(current_stop, o) - adj
            else:
                fill = max(current_stop, o) + adj
            return ExitFill(fill, ts, "STOP", True)

        if stop_hit:
            adj = _slippage_adj(current_stop, True)
            if side == "long":
                fill = min(current_stop, o) - adj
            else:
                fill = max(current_stop, o) + adj
            return ExitFill(fill, ts, "STOP", False)

        if target_hit and target is not None:
            if side == "long":
                fill = max(target, o)   # limit — no slippage
            else:
                fill = min(target, o)
            return ExitFill(fill, ts, "TARGET", False)

    # EOD exit — no exit within regular trading bars
    if not bars:
        return ExitFill(entry_price, entry_bar_ts, "EOD_DATA_GAP", False)

    last_bar = bars[-1]
    last_close = _to_dec(last_bar["close"])
    adj = _slippage_adj(last_close, True)
    if side == "long":
        fill = last_close - adj
    else:
        fill = last_close + adj

    if eod_exit_at_close:
        return ExitFill(fill, last_bar["ts"], "EOD", False)

    # Bars ran out before eod_ts with eod_exit_at_close=False → data gap
    return ExitFill(fill, last_bar["ts"], "EOD_DATA_GAP", False)


def tick_round_down_simple(price: Decimal, tick: Decimal) -> Decimal:
    """Round price down to the nearest tick."""
    return (price // tick) * tick
