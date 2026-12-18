"""Fill model for the bar-based backtest simulator.

All fills use 1-minute OHLCV bars. Bars are dicts with keys:
  ts: str (UTC ISO), open: Decimal, high: Decimal, low: Decimal, close: Decimal, volume: int

The bar labelled time t covers [t, t+1min). It is observable at t+1min.
So decisions use only bars with ts < current_time.

Bars are processed in ascending ts order. The entry bar is excluded from exit
simulation (exits start from the bar AFTER the entry bar), except for the same-bar
stop rule (spec §5.4): if the entry bar's range also hits the stop, that stop
is taken immediately (conservative).

Fidelity brackets (contract v1.6) — two bar-resolution unknowns, each resolved one way
per run so a verdict can be required to hold under both readings:

* ``fill_mode`` (resting LIMIT orders only: production entry limits, profit targets):
  ``"touch"`` fills when the bar's low (buy) / high (sell) reaches the limit;
  ``"through"`` fills only when price traded at least one tick through it (a touch-only
  fill depends on queue position live and is adversely selected). Stop orders are
  marketable on trigger and unaffected.
* ``exit_order`` — order of the adverse and favourable extremes inside one bar:
  ``"stop_first"`` (default, the historical behaviour for stop vs target): the stop in
  force at the bar's start is checked first and wins over a target in the same bar; a
  breakeven trigger counts only when the bar CLOSES at least one tick through the trigger
  (the live monitor polls the BID, so a wick may never be seen and the bid sits under
  the last trade) and the moved stop is active from
  the next bar; no target or breakeven trigger inside the entry bar (the high may precede
  the fill). ``"target_first"``: the favourable extreme comes first — a target beats the
  stop in the same bar (also in the entry bar: the high may follow the fill), a breakeven
  trigger fires on the bar high and the moved stop is checked against the same bar's low
  (path open → high → low). ``same_bar_ambiguity`` flags every bar where the two orders
  could disagree.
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


FILL_MODES: tuple[str, ...] = ("touch", "through")
EXIT_ORDERS: tuple[str, ...] = ("stop_first", "target_first")


def tick_size(price: Decimal) -> Decimal:
    return Decimal("0.01") if price >= Decimal("1") else Decimal("0.0001")


def check_fill_mode(fill_mode: str) -> None:
    if fill_mode not in FILL_MODES:
        raise ValueError(f"fill_mode must be one of {FILL_MODES}, got {fill_mode!r}")


def check_exit_order(exit_order: str) -> None:
    if exit_order not in EXIT_ORDERS:
        raise ValueError(f"exit_order must be one of {EXIT_ORDERS}, got {exit_order!r}")


def buy_limit_fills(low: Decimal, limit: Decimal, fill_mode: str = "touch") -> bool:
    """A resting buy limit fills in a bar with this low (see ``fill_mode``). Pure."""
    if fill_mode == "through":
        return low <= limit - tick_size(limit)
    return low <= limit


def sell_limit_fills(high: Decimal, limit: Decimal, fill_mode: str = "touch") -> bool:
    """A resting sell limit fills in a bar with this high (see ``fill_mode``). Pure."""
    if fill_mode == "through":
        return high >= limit + tick_size(limit)
    return high >= limit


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
    fill_mode: str = "touch",
) -> EntryFill:
    """Production limit entry: fill on first bar with low <= limit (long; ``fill_mode``
    "through" needs low <= limit - 1 tick).

    Fill price = min(limit_price, bar.open). No slippage on limit fills.
    Returns TTL_EXPIRED if no fill within TTL.
    Only for long side currently (production is long-only confirm mode).
    """
    check_fill_mode(fill_mode)
    for bar in bars:
        ts = bar["ts"]
        if ts >= ttl_end_ts:
            return EntryFill(False, None, None, "TTL_EXPIRED")
        lo = _to_dec(bar["low"])
        o = _to_dec(bar["open"])
        if side == "long" and buy_limit_fills(lo, limit_price, fill_mode):
            fill_price = min(limit_price, o)
            return EntryFill(True, fill_price, ts, None)
        if side == "short" and sell_limit_fills(_to_dec(bar["high"]), limit_price, fill_mode):
            fill_price = max(limit_price, o)
            return EntryFill(True, fill_price, ts, None)

    return EntryFill(False, None, None, "TTL_EXPIRED")


def try_exit(  # noqa: C901 — refactor debt (split this function)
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
    fill_mode: str = "touch",
    exit_order: str = "stop_first",
) -> ExitFill:
    """Simulate exit: stop, target, breakeven, or EOD — whichever comes first.

    Same-bar rule: if the entry bar's range also reaches the stop (long: bar.low <= stop),
    exit at stop immediately (for a resting buy limit the fill precedes any trade below
    it, so this is certain). ``exit_order`` / ``fill_mode``: see the module docstring.
    """
    check_fill_mode(fill_mode)
    check_exit_order(exit_order)
    tick = tick_size(entry_price)
    long = side == "long"
    target_first = exit_order == "target_first"

    def _slippage_adj(price: Decimal) -> Decimal:
        adj = tick * slippage_ticks_exit
        if slippage_bps > 0:
            adj += slippage_bps * Decimal("0.0001") * price
        return adj

    def _stop_fill(level: Decimal, o: Decimal) -> Decimal:
        adj = _slippage_adj(level)
        return min(level, o) - adj if long else max(level, o) + adj

    def _target_hit(h: Decimal, lo: Decimal) -> bool:
        if target is None:
            return False
        return sell_limit_fills(h, target, fill_mode) if long else buy_limit_fills(
            lo, target, fill_mode)

    def _stop_hit(level: Decimal, h: Decimal, lo: Decimal) -> bool:
        return lo <= level if long else h >= level

    be_trigger: Decimal | None = None
    if breakeven_at_r is not None:
        be_trigger = (entry_price + breakeven_at_r * (entry_price - stop) if long
                      else entry_price - breakeven_at_r * (stop - entry_price))

    def _be_reached(price: Decimal) -> bool:
        assert be_trigger is not None
        return price >= be_trigger if long else price <= be_trigger

    entry_lo = _to_dec(entry_bar["low"])
    entry_hi = _to_dec(entry_bar["high"])
    entry_stop_hit = _stop_hit(stop, entry_hi, entry_lo)
    # target_first: the entry bar's high may follow the fill (the open precedes it, so
    # the target fills at its limit price, never at the open)
    if target_first and target is not None and _target_hit(entry_hi, entry_lo):
        return ExitFill(target, entry_bar_ts, "TARGET", entry_stop_hit)
    if entry_stop_hit:
        fill = _stop_fill(stop, _to_dec(entry_bar["open"]))
        return ExitFill(fill, entry_bar_ts, "STOP",
                        target is not None and _target_hit(entry_hi, entry_lo))

    current_stop = stop
    breakeven_triggered = False

    for bar in bars:
        ts = bar["ts"]
        h = _to_dec(bar["high"])
        lo = _to_dec(bar["low"])
        o = _to_dec(bar["open"])

        # EOD: exit at the open of the bar labelled eod_ts (eod_exit_at_close: after loop)
        if not eod_exit_at_close and ts >= eod_ts:
            adj = _slippage_adj(o)
            return ExitFill(o - adj if long else o + adj, ts, "EOD", False)

        target_hit = _target_hit(h, lo)
        be_wick = (be_trigger is not None and not breakeven_triggered
                   and _be_reached(h if long else lo))

        if target_first:
            # path open -> favourable extreme -> adverse extreme
            if target_hit:
                assert target is not None
                return ExitFill(max(target, o) if long else min(target, o),
                                ts, "TARGET", _stop_hit(current_stop, h, lo))
            if be_wick:
                current_stop = breakeven_stop(entry_price, long)
                breakeven_triggered = True
            if _stop_hit(current_stop, h, lo):
                return ExitFill(_stop_fill(current_stop, o), ts, "STOP", be_wick)
            continue

        # stop_first: path open -> adverse extreme -> favourable extreme -> close
        if _stop_hit(current_stop, h, lo):
            return ExitFill(_stop_fill(current_stop, o), ts, "STOP", target_hit or be_wick)
        if target_hit:
            assert target is not None
            return ExitFill(max(target, o) if long else min(target, o), ts, "TARGET", False)
        # the live monitor triggers on the BID (orb_stops._should_move_to_breakeven); the
        # pessimistic reading puts the bid one tick under the bar's last trade
        if be_trigger is not None and not breakeven_triggered and _be_reached(
                _to_dec(bar["close"]) - tick if long else _to_dec(bar["close"]) + tick):
            current_stop = breakeven_stop(entry_price, long)
            breakeven_triggered = True

    # EOD exit — no exit within regular trading bars
    if not bars:
        return ExitFill(entry_price, entry_bar_ts, "EOD_DATA_GAP", False)

    last_bar = bars[-1]
    last_close = _to_dec(last_bar["close"])
    adj = _slippage_adj(last_close)
    fill = last_close - adj if long else last_close + adj

    if eod_exit_at_close:
        return ExitFill(fill, last_bar["ts"], "EOD", False)

    # Bars ran out before eod_ts with eod_exit_at_close=False → data gap
    return ExitFill(fill, last_bar["ts"], "EOD_DATA_GAP", False)


def breakeven_stop(entry_price: Decimal, long: bool = True) -> Decimal:
    """The moved stop, like live orb_stops._stop_tick: the entry rounded to the broker tick
    toward breakeven-or-better (UP for a long's sell stop, DOWN for a short's)."""
    from decimal import ROUND_DOWN, ROUND_UP  # noqa: PLC0415
    return entry_price.quantize(tick_size(entry_price),
                                rounding=ROUND_UP if long else ROUND_DOWN)


def tick_round_down_simple(price: Decimal, tick: Decimal) -> Decimal:
    """Round price down to the nearest tick."""
    return (price // tick) * tick
