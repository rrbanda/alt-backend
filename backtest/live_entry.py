"""Live-parity entry model for ``entry_mode="production_confirm_limit"`` (production preset).

Reproduces the live ORB entry path on 1-minute bars. Live sources of truth:

* crossing detector — ``app/brokers/orb_stream.py:310-338`` (fires when the previous trade
  was <= OR_high and the current one is > OR_high; re-arms after any trade <= OR_high);
  OR finalized/armed at 09:35:30 ET (``finalize_opening_range``).
* 60 s confirmation — ``app/orb_entry.py:_confirm_and_enter`` (``candle_confirm_seconds``):
  the last trade 60 s after the trigger must still be > OR_high (else
  CANDLE_CLOSE_REJECTED), then the SPY relative-strength check
  (``_check_relative_strength``: reject when stock move from prior close <
  SPY move - 0.005), then the trigger is capped at entry_limit.
* ``process_breakout_signal`` — ``_check_entry_preconditions`` (bullish OR, window, entry
  limit), daily loss gate, ``check_entry_allowed`` (max open positions), quote
  classification (``_fetch_and_classify_quote``: retest when last > entry_limit), sizing at
  ``max(submitted_limit, _worst_entry_price(...))`` (``app/orb_entry.py:776-783``), then
  ``compute_entry_size`` (one regime haircut).
* order — limit at entry_limit = OR_high + 0.025*ATR (never chases, ``orb_signal.py:86``),
  TTL ``entry_ttl_seconds`` (60) or ``entry_retest_ttl_seconds`` (600) for retests
  (``orb_persist_entry.py:358``); ETF-floor names get a market order. A zero-fill cancel
  re-arms the symbol once (``orb_entry.py:_poll_cancel_until_terminal``: 2 attempts max);
  a fill ends the symbol for the session.

Bar model (no look-ahead: a decision at bar-start time T uses only bars with ts < T):

* The bar stamped t covers [t, t+60s) and is observable at t+60s.
* Crossing in bar b: armed (last known price <= OR_high) and b.high > OR_high; or not armed,
  b.low <= OR_high and b.close > OR_high (a dip then a rise inside the bar — certain because
  the close is the last trade). Not armed with low <= OR_high < high but close <= OR_high is
  *ambiguous* (the rise may precede the dip): counted, and resolved by ``ambiguity_mode``
  (below). After every
  bar the detector is armed iff close <= OR_high. Initial state at the 09:35 bar (live arms
  at 09:35:30, mid-bar) depends on ``ambiguity_mode``: optimistic = armed iff its open <=
  OR_high and crossings in the whole bar count; conservative = no crossing in the 09:35
  bar counts and the detector starts at 09:36, armed iff the 09:35 close <= OR_high.
* The trigger time inside bar b is unknown, so the confirmation instant (trigger + 60 s)
  falls somewhere in bar b+1. Conservative choice: confirm on the *last* trade of bar b+1
  (its close; bar b's close when b+1 has no trades) and decide at T = b+2 start. The
  confirmation is counted *ambiguous* when b+1's open and close lie on different sides of
  OR_high. SPY's price for the relative-strength check uses the same instant (SPY bar
  b+1 close; missing -> fail open, like live).
* ``ambiguity_mode`` (``StrategyParams.ambiguity_mode``) resolves both kinds of ambiguity
  the same way. ``"conservative"`` (default): an ambiguous crossing is no crossing, and an
  ambiguous confirmation is decided on b+1's close (so open > OR_high >= close rejects).
  ``"optimistic"``: an ambiguous crossing is a crossing at the level, and an ambiguous
  confirmation passes — on b+1's close when it is above OR_high, else on b+1's open (a real
  trade above OR_high that may have been the confirmation instant). Certain outcomes are
  identical in both modes; ``DayCounters`` reports how many ambiguities each mode resolved
  as a crossing / pass (``*_resolved_true``). A robust result agrees across both modes.
* An order placed at T rests from bar T on; it fills in the first bar with ts < T + TTL
  whose low <= limit, at min(limit, open) (gap-down-through fills at the open, never above
  the limit). ETF market orders fill at the open of the first bar >= T plus the configured
  entry slippage. Partial fills are not modelled.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.research.alt_orb import BASE_RULES, SessionRules
from backtest.fills import buy_limit_fills, check_fill_mode

ONE_MIN = timedelta(minutes=1)
AMBIGUITY_MODES = ("conservative", "optimistic")
MAX_ENTRY_ATTEMPTS = 2  # orb_entry._poll_cancel_until_terminal: re-arm while rearm_count < 2


def parse_ts(ts: Any) -> datetime:
    if isinstance(ts, datetime):
        return ts
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))


# ---------------------------------------------------------------------------
# Pure rules (single source: thin wrappers over live code where it is pure)
# ---------------------------------------------------------------------------


# TODO(live-parity): lift a pure ``relative_weakness(latest, prior, spy_last, spy_prior,
# tolerance)`` helper (and a module-level _RS_TOLERANCE) into app/orb_entry.py, have
# _check_relative_strength call it, and import it here and in backtest/config.py instead
# of restating the rule and the 0.005 tolerance (live is an async coroutine today).
def relative_weakness(
    latest_price: Decimal,
    stock_prior_close: Decimal | None,
    spy_last: Decimal | None,
    spy_prior_close: Decimal | None,
    tolerance: Decimal,
) -> bool:
    """``app.orb_entry._check_relative_strength`` (async in live, so re-stated here and
    pinned by a parity test against the live coroutine). True = reject. Fails open on
    missing data exactly like live: no SPY prior close -> check skipped; no SPY last /
    no stock prior close -> not weak."""
    if spy_prior_close is None or spy_prior_close <= 0:
        return False
    if spy_last is None or not stock_prior_close or Decimal(str(stock_prior_close)) <= 0:
        return False
    prior = Decimal(str(stock_prior_close))
    stock_move = (latest_price - prior) / prior
    spy_move = (spy_last - spy_prior_close) / spy_prior_close
    return stock_move < spy_move - tolerance


def is_retest(last: Decimal, entry_limit: Decimal) -> bool:
    """``app.orb_signal._fetch_and_classify_quote``: retest when the last trade > limit."""
    return last > entry_limit


def bar_crossing(armed: bool, high: Decimal, low: Decimal, close: Decimal,
                 or_high: Decimal, ambiguity_mode: str = "conservative") -> tuple[bool, bool]:
    """(crossed, ambiguous) for one bar given the detector state entering it.

    Uses the live crossing predicate ``alt_orb.is_breakout(last, or_high, prev)`` on the
    bar's extreme prices: armed -> prev <= OR_high, last = high; not armed -> a dip to the
    low re-arms the detector and the close (the last trade, so after the dip) must cross.
    An ambiguous bar (not armed, low <= OR_high < high, close <= OR_high) is no crossing in
    ``conservative`` mode and a crossing in ``optimistic`` mode.
    """
    from app.research.alt_orb import is_breakout  # noqa: PLC0415

    if armed:
        return is_breakout(high, or_high, or_high), False
    if low <= or_high:
        if is_breakout(close, or_high, low):
            return True, False
        ambiguous = high > or_high
        return ambiguous and ambiguity_mode == "optimistic", ambiguous
    return False, False


def confirm_price(
    open_: Decimal, close: Decimal, or_high: Decimal, ambiguity_mode: str = "conservative",
) -> tuple[Decimal, bool]:
    """(latest, ambiguous) for the confirmation bar b+1.

    Ambiguous when open and close lie on different sides of OR_high. Conservative: the
    close (last trade) decides. Optimistic: an ambiguous confirmation passes — the close
    when above OR_high, else the open (a trade above OR_high).
    """
    ambiguous = (open_ > or_high) != (close > or_high)
    if ambiguous and ambiguity_mode == "optimistic" and close <= or_high:
        return open_, True
    return close, ambiguous


def worst_entry_and_limit(
    entry_limit: Decimal, or_high: Decimal, is_etf_floor: bool, last: Decimal,
) -> tuple[Decimal, Decimal, bool, str]:
    """(worst_entry, submitted_limit, is_retest, order_type) as ``process_breakout_signal``
    resolves them (``app/orb_entry.py:767-783``).

    ``_worst_entry_price`` is called directly. ``_calculate_entry_limit`` always returns
    ``entry_limit`` (it only logs), so it is not called per signal — the parity test pins
    ``submitted == _calculate_entry_limit(...)`` for breakout, retest and ETF cases.
    """
    from app.orb_signal import _worst_entry_price  # noqa: PLC0415

    retest = is_retest(last, entry_limit)
    submitted = entry_limit
    worst = max(submitted, _worst_entry_price(entry_limit, or_high, is_etf_floor, last))
    return worst, submitted, retest, ("market" if is_etf_floor else "limit")


def entry_precondition(
    is_bullish: bool, entry_limit: Decimal | None, stop_reference: Decimal | None,
    trigger_price: Decimal, observed_at: datetime, session_close: datetime,
    finalized_at: datetime, rules: SessionRules = BASE_RULES,
) -> str | None:
    """``app.orb_signal._check_entry_preconditions`` called directly (base rules unless a
    session's playbook rules are passed; the engine applies its playbook cutoff itself)."""
    from app.orb_signal import _check_entry_preconditions  # noqa: PLC0415

    cand = {"is_bullish": is_bullish, "entry_limit": entry_limit,
            "stop_reference": stop_reference}
    return _check_entry_preconditions(cand, trigger_price, observed_at, session_close,
                                      finalized_at, rules)


# ---------------------------------------------------------------------------
# Point-in-time regime inputs (app/orb_session.py:_check_spy_regime)
# ---------------------------------------------------------------------------


def spy_regime(spy_daily: Sequence[tuple[date, float]], d: date) -> tuple[float | None, bool]:
    """(spy_prior_close, spy_below_sma200) as live computes them before session ``d``.

    Live fetches SPY daily bars over the 310 calendar days before the session (ending at
    the prior session), sets prior_close = last close and, with >= 200 bars,
    below = last < mean(last 200) in float arithmetic (orb_session.py:88-101).
    """
    start = d - timedelta(days=310)
    closes = [c for dd, c in spy_daily if start <= dd < d]
    if len(closes) < 2:
        return None, False
    last = closes[-1]
    below = False
    if len(closes) >= 200:
        below = last < sum(closes[-200:]) / 200
    return last, below


def vix_stress(vixy_daily: Sequence[tuple[date, float]], d: date) -> bool:
    """Live VIX stress flag: VIXY rose > 5 % between the last two daily closes in the 5
    calendar days before the session (spike only; orb_session._check_spy_regime). Fails open."""
    start = d - timedelta(days=5)
    closes = [c for dd, c in vixy_daily if start <= dd < d]
    if len(closes) < 2 or closes[-2] <= 0:
        return False
    return (closes[-1] - closes[-2]) / closes[-2] * 100 > 5.0


# ---------------------------------------------------------------------------
# Per-day multi-symbol simulation
# ---------------------------------------------------------------------------


@dataclass
class EntryCandidate:
    symbol: str
    or_high: Decimal
    or_low: Decimal
    atr14: Decimal
    is_bullish: bool
    is_etf_floor: bool
    prior_close: Decimal | None
    entry_limit: Decimal | None
    stop_reference: Decimal | None
    payload: Any = None  # engine's Candidate


@dataclass
class SizingDecision:
    quantity: int
    planned_risk: Decimal
    rejection: str | None = None
    info: Any = None


@dataclass
class EntryFillEvent:
    cand: EntryCandidate
    fill_bar: dict  # type: ignore[type-arg]
    fill_price: Decimal
    quantity: int
    planned_risk: Decimal
    worst_entry: Decimal
    order_type: str
    entry_type: str  # breakout | retest | etf_market
    signal_ts: datetime
    decision_ts: datetime
    confirm_ambiguous: bool
    sizing_info: Any = None


@dataclass
class DayCounters:
    crossings: int = 0
    cross_ambiguous: int = 0
    confirm_ambiguous: int = 0
    # ambiguities the active ambiguity_mode resolved as a crossing / a passed confirmation
    cross_ambiguous_resolved_true: int = 0
    confirm_ambiguous_resolved_true: int = 0
    confirm_rejected: int = 0
    rs_rejected: int = 0
    precondition_rejected: int = 0
    sizing_rejected: int = 0
    orders_breakout: int = 0
    orders_retest: int = 0
    orders_etf_market: int = 0
    fills: int = 0
    ttl_expired: int = 0
    rearms: int = 0

    def add(self, other: DayCounters) -> None:
        for k in vars(self):
            setattr(self, k, getattr(self, k) + getattr(other, k))


@dataclass
class _SymState:
    cand: EntryCandidate
    bars: dict[datetime, dict]  # type: ignore[type-arg]
    armed: bool | None = None
    state: str = "WAIT"  # WAIT | CONFIRMING | WORKING | DONE
    signal_ts: datetime | None = None
    confirm_bar_ts: datetime | None = None
    fallback_close: Decimal | None = None
    order: dict[str, Any] = field(default_factory=dict)
    attempts: int = 0


@dataclass
class DayContext:
    session_close: datetime
    finalized_at: datetime
    entry_cutoff: datetime
    first_bar: datetime          # 09:35 ET
    spy_prior_close: Decimal | None
    rs_filter: bool
    rs_tolerance: Decimal
    entry_ttl_seconds: int
    retest_ttl_seconds: int
    confirm_seconds: int = 60
    ambiguity_mode: str = "conservative"   # see module docstring
    market_slippage: Callable[[Decimal], Decimal] = lambda p: Decimal("0")
    fill_mode: str = "touch"               # backtest.fills.FILL_MODES (limit orders only)


Sizer = Callable[[EntryCandidate, datetime, Decimal, Decimal], SizingDecision]
OnOrder = Callable[[EntryCandidate, datetime, Decimal, int, Decimal], None]
OnCancel = Callable[[EntryCandidate, datetime], None]
OnFill = Callable[[EntryFillEvent], None]
OnReject = Callable[[str, datetime, str], None]


def _expire_orders(
    states: list[_SymState], t: datetime, counters: DayCounters,
    on_cancel: OnCancel, on_reject: OnReject,
) -> None:
    """(1) TTL expiry at t: cancel, reject, and re-arm the symbol while attempts remain."""
    for s in states:
        if s.state == "WORKING" and t >= s.order["ttl_end"]:
            counters.ttl_expired += 1
            on_cancel(s.cand, s.order["ttl_end"])
            on_reject(s.cand.symbol, s.order["ttl_end"], "TTL_EXPIRED")
            s.attempts += 1
            if s.attempts < MAX_ENTRY_ATTEMPTS:
                counters.rearms += 1
                s.state = "WAIT"
            else:
                s.state = "DONE"
            s.order = {}


def _try_fill(
    s: _SymState, t: datetime, bar: dict, o: Decimal, lo: Decimal,  # type: ignore[type-arg]
    ctx: DayContext, counters: DayCounters, on_fill: OnFill,
) -> None:
    """A working order fills in bar t (market at the open + slippage, limit per fill_mode)."""
    if not (s.state == "WORKING" and t >= s.order["placed_at"] and t < s.order["ttl_end"]):
        return
    fill: Decimal | None = None
    if s.order["order_type"] == "market":
        fill = o + ctx.market_slippage(o)
    elif buy_limit_fills(lo, s.order["limit"], ctx.fill_mode):
        fill = min(s.order["limit"], o)
    if fill is None:
        return
    counters.fills += 1
    s.state = "DONE"
    on_fill(EntryFillEvent(
        cand=s.cand, fill_bar=bar, fill_price=fill,
        quantity=s.order["qty"], planned_risk=s.order["planned_risk"],
        worst_entry=s.order["worst"], order_type=s.order["order_type"],
        entry_type=s.order["entry_type"], signal_ts=s.order["signal_ts"],
        decision_ts=s.order["placed_at"],
        confirm_ambiguous=s.order["confirm_ambiguous"],
        sizing_info=s.order["sizing_info"],
    ))
    s.order = {}


def _detect_crossing(
    s: _SymState, t: datetime, o: Decimal, h: Decimal, lo: Decimal, c: Decimal,
    ctx: DayContext, counters: DayCounters,
) -> None:
    """Crossing detector for bar t; a crossing while WAIT (before the cutoff) starts the
    60 s confirmation."""
    # OR finalization (live: 09:35:30). The 09:35 bar mixes trades before and after
    # the arming instant, so whether a crossing in it counts is an intra-bar
    # ambiguity like any other: conservative = no crossing in the 09:35 bar can be
    # attributed to 09:35:30-09:36:00, the detector starts at 09:36 armed iff the
    # 09:35 close <= OR_high (the last trade before 09:36, exactly live's state
    # then unless it already fired); optimistic = armed from the 09:35 open and
    # every crossing in the bar counts (also those before 09:35:30).
    if t == ctx.first_bar and s.armed is None \
            and ctx.ambiguity_mode == "conservative":
        s.armed = c <= s.cand.or_high
        return
    # crossing detector runs on every trade after finalization (orb_stream.py:322)
    armed = (o <= s.cand.or_high) if s.armed is None else s.armed
    crossed, ambiguous = bar_crossing(armed, h, lo, c, s.cand.or_high,
                                      ctx.ambiguity_mode)
    if ambiguous:
        counters.cross_ambiguous += 1
        counters.cross_ambiguous_resolved_true += int(crossed)
    s.armed = c <= s.cand.or_high
    # on_breakout_handler: only while entries are open, no pending confirmation and
    # no live entry for the symbol (sess.session_entries)
    if crossed and s.state == "WAIT" and t < ctx.entry_cutoff:
        counters.crossings += 1
        s.state = "CONFIRMING"
        s.signal_ts = t
        s.confirm_bar_ts = t + ONE_MIN
        s.fallback_close = c


def simulate_entries(
    cands: Sequence[EntryCandidate],
    bars_by_symbol: dict[str, list[dict]],  # type: ignore[type-arg]
    spy_bars: dict[datetime, dict],  # type: ignore[type-arg]
    ctx: DayContext,
    sizer: Sizer,
    on_order: OnOrder,
    on_cancel: OnCancel,
    on_fill: OnFill,
    on_reject: OnReject,
) -> DayCounters:
    """Step every candidate minute by minute through the live entry state machine.

    Within a minute T: (1) TTL expiries at T, (2) confirmations due at T (decisions, in
    candidate rank order — they read portfolio state through ``sizer``), (3) the bar
    stamped T for fills and crossing detection.
    """
    if ctx.confirm_seconds != 60:
        raise ValueError("bar model supports confirm_seconds=60 only (1-minute bars)")
    if ctx.ambiguity_mode not in AMBIGUITY_MODES:
        raise ValueError(f"ambiguity_mode must be one of {AMBIGUITY_MODES}")
    check_fill_mode(ctx.fill_mode)
    counters = DayCounters()
    states: list[_SymState] = []
    for ec in cands:
        bars = {parse_ts(b["ts"]): b for b in bars_by_symbol.get(ec.symbol, [])}
        states.append(_SymState(cand=ec, bars=bars))

    t = ctx.first_bar
    end = ctx.session_close
    while t < end:
        _expire_orders(states, t, counters, on_cancel, on_reject)
        # (2) confirmations due at t
        for s in states:
            if s.state == "CONFIRMING" and s.confirm_bar_ts is not None \
                    and t >= s.confirm_bar_ts + ONE_MIN:
                _confirm(s, t, spy_bars, ctx, sizer, on_order, on_reject, counters)
        # (3) bar t
        for s in states:
            bar = s.bars.get(t)
            if bar is None:
                continue
            o, h = Decimal(str(bar["open"])), Decimal(str(bar["high"]))
            lo, c = Decimal(str(bar["low"])), Decimal(str(bar["close"]))
            _try_fill(s, t, bar, o, lo, ctx, counters, on_fill)
            _detect_crossing(s, t, o, h, lo, c, ctx, counters)
        t += ONE_MIN
    # a confirmation whose instant is past the close never resolves; nothing to do
    return counters


def _confirm(
    s: _SymState, t: datetime, spy_bars: dict[datetime, dict],  # type: ignore[type-arg]
    ctx: DayContext, sizer: Sizer, on_order: OnOrder, on_reject: OnReject,
    counters: DayCounters,
) -> None:
    c = s.cand
    assert s.confirm_bar_ts is not None and s.signal_ts is not None
    s.state = "WAIT"
    # _confirm_and_enter: entries closed -> confirmation expires silently; nothing later
    if t >= ctx.entry_cutoff:
        s.state = "DONE"
        return
    cb = s.bars.get(s.confirm_bar_ts)
    ambiguous = False
    if cb is not None:
        latest, ambiguous = confirm_price(Decimal(str(cb["open"])), Decimal(str(cb["close"])),
                                          c.or_high, ctx.ambiguity_mode)
    else:
        assert s.fallback_close is not None
        latest = s.fallback_close
    if ambiguous:
        counters.confirm_ambiguous += 1
        counters.confirm_ambiguous_resolved_true += int(latest > c.or_high)
    if latest <= c.or_high:
        counters.confirm_rejected += 1
        on_reject(c.symbol, t, "CANDLE_CLOSE_REJECTED")
        return
    if ctx.rs_filter:
        sb = spy_bars.get(s.confirm_bar_ts)
        spy_last = Decimal(str(sb["close"])) if sb is not None else None
        if relative_weakness(latest, c.prior_close, spy_last, ctx.spy_prior_close,
                             ctx.rs_tolerance):
            counters.rs_rejected += 1
            on_reject(c.symbol, t, "RELATIVE_WEAKNESS")
            return
    # cap the trigger at entry_limit (orb_entry.py:389)
    trigger = latest if (not c.entry_limit or latest <= c.entry_limit) else c.entry_limit
    reason = entry_precondition(c.is_bullish, c.entry_limit, c.stop_reference, trigger, t,
                                ctx.session_close, ctx.finalized_at)
    if reason:
        counters.precondition_rejected += 1
        on_reject(c.symbol, t, reason)
        return
    assert c.entry_limit is not None and c.stop_reference is not None
    worst, submitted, retest, order_type = worst_entry_and_limit(
        c.entry_limit, c.or_high, c.is_etf_floor, latest)
    dec = sizer(c, t, worst, c.stop_reference)
    if dec.rejection is not None or dec.quantity <= 0:
        counters.sizing_rejected += 1
        on_reject(c.symbol, t, dec.rejection or "ZERO_QTY")
        return
    ttl = ctx.retest_ttl_seconds if retest else ctx.entry_ttl_seconds
    entry_type = "etf_market" if order_type == "market" else ("retest" if retest else "breakout")
    if entry_type == "etf_market":
        counters.orders_etf_market += 1
    elif retest:
        counters.orders_retest += 1
    else:
        counters.orders_breakout += 1
    s.order = {
        "placed_at": t, "ttl_end": t + timedelta(seconds=ttl), "limit": submitted,
        "worst": worst, "qty": dec.quantity, "planned_risk": dec.planned_risk,
        "order_type": order_type, "entry_type": entry_type, "signal_ts": s.signal_ts,
        "confirm_ambiguous": ambiguous, "sizing_info": dec.info,
    }
    if order_type == "market":
        # market orders do not expire on the entry TTL; keep them working to the close
        s.order["ttl_end"] = ctx.session_close
    s.state = "WORKING"
    on_order(c, t, worst, dec.quantity, dec.planned_risk)
