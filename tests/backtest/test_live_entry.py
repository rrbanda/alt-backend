"""Synthetic minute-bar scenarios for the live-parity entry model (backtest/live_entry.py)
and the production day loop (engine._run_day_production)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from backtest.config import CostModel, production
from backtest.live_entry import (
    DayContext,
    EntryCandidate,
    EntryFillEvent,
    SizingDecision,
    simulate_entries,
    spy_regime,
    vix_stress,
)

ET = ZoneInfo("America/New_York")
D = date(2024, 3, 5)  # Tuesday, EST (UTC-5)
OR_HIGH = Decimal("50.00")
OR_LOW = Decimal("49.00")
ATR = Decimal("2.00")  # entry_limit = 50 + 0.025*2 = 50.05
LIMIT = Decimal("50.05")


def et(h: int, m: int, s: int = 0) -> datetime:
    return datetime(D.year, D.month, D.day, h, 0, s, tzinfo=ET) + timedelta(minutes=m)


def bar(h: int, m: int, o: str, hi: str, lo: str, c: str, sym: str = "XYZ") -> dict[str, Any]:
    ts = et(h, m).astimezone(UTC).isoformat().replace("+00:00", "Z")
    return {"ts": ts, "symbol": sym, "open": Decimal(o), "high": Decimal(hi),
            "low": Decimal(lo), "close": Decimal(c), "volume": 1000}


def flat(h: int, m: int, px: str = "49.80", sym: str = "XYZ") -> dict[str, Any]:
    return bar(h, m, px, px, px, px, sym)


def cand(**kw: Any) -> EntryCandidate:
    base: dict[str, Any] = dict(
        symbol="XYZ", or_high=OR_HIGH, or_low=OR_LOW, atr14=ATR, is_bullish=True,
        is_etf_floor=False, prior_close=Decimal("48.00"), entry_limit=LIMIT,
        stop_reference=OR_LOW,
    )
    base.update(kw)
    return EntryCandidate(**base)


def ctx(**kw: Any) -> DayContext:
    close = et(16, 0)
    base: dict[str, Any] = dict(
        session_close=close, finalized_at=et(9, 35, 30), entry_cutoff=close - timedelta(minutes=30),
        first_bar=et(9, 35), spy_prior_close=None, rs_filter=False,
        rs_tolerance=Decimal("0.005"), entry_ttl_seconds=60, retest_ttl_seconds=600,
    )
    base.update(kw)
    return DayContext(**base)


class Recorder:
    def __init__(self, qty: int = 100, rejection: str | None = None) -> None:
        self.qty, self.rejection = qty, rejection
        self.orders: list[tuple[datetime, Decimal, int]] = []
        self.cancels: list[datetime] = []
        self.fills: list[EntryFillEvent] = []
        self.rejects: list[tuple[datetime, str]] = []
        self.sizer_calls: list[tuple[datetime, Decimal]] = []

    def sizer(
        self, c: EntryCandidate, t: datetime, worst: Decimal, stop: Decimal
    ) -> SizingDecision:
        self.sizer_calls.append((t, worst))
        if self.rejection:
            return SizingDecision(0, Decimal("0"), self.rejection)
        return SizingDecision(self.qty, (worst - stop) * self.qty)

    def run(self, bars: list[dict[str, Any]], c: EntryCandidate | None = None,
            spy: list[dict[str, Any]] | None = None, **ctx_kw: Any) -> Any:
        from backtest.live_entry import parse_ts  # noqa: PLC0415
        spy_bars = {parse_ts(b["ts"]): b for b in (spy or [])}
        return simulate_entries(
            [c or cand()], {"XYZ": bars}, spy_bars, ctx(**ctx_kw), self.sizer,
            lambda cc, t, w, q, r: self.orders.append((t, w, q)),
            lambda cc, t: self.cancels.append(t),
            self.fills.append,
            lambda s, t, why: self.rejects.append((t, why)),
        )


def test_breakout_confirm_then_marketable_limit_fills_next_bar() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "50.02"),   # crossing
            bar(9, 37, "50.02", "50.04", "50.00", "50.03"),               # confirm: 50.03 > OR_high
            bar(9, 38, "50.04", "50.20", "50.01", "50.15")]               # order rests from 09:38
    r = Recorder()
    k = r.run(bars)
    assert k.crossings == 1 and k.orders_breakout == 1
    assert r.orders[0][0] == et(9, 38)            # decided at end of the confirm bar
    assert r.orders[0][1] == LIMIT                # sized at entry_limit, not OR_high
    assert r.fills[0].fill_price == Decimal("50.04")  # min(limit, open)
    assert r.fills[0].entry_type == "breakout"


def test_retest_rests_at_limit_and_fills_on_pullback_within_600s() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.60", "49.90", "50.50"),
            bar(9, 37, "50.50", "50.80", "50.40", "50.70")]  # confirm 50.70 > limit -> retest
    bars += [bar(9, 38 + i, "50.70", "50.90", "50.30", "50.60") for i in range(5)]
    bars.append(bar(9, 43, "50.40", "50.45", "50.02", "50.10"))  # low <= 50.05 -> fill
    r = Recorder()
    k = r.run(bars)
    assert k.orders_retest == 1
    ev = r.fills[0]
    assert ev.entry_type == "retest" and ev.fill_price == LIMIT  # never chases above limit
    assert ev.fill_bar["ts"].startswith("2024-03-05T14:43")


def test_retest_gap_down_through_limit_fills_at_open() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.60", "49.90", "50.50"),
            bar(9, 37, "50.50", "50.80", "50.40", "50.70"),
            bar(9, 38, "49.95", "50.00", "49.80", "49.90")]
    r = Recorder()
    r.run(bars)
    assert r.fills[0].fill_price == Decimal("49.95")


def test_retest_never_returns_expires_and_rearms_once() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.60", "49.90", "50.50"),
            bar(9, 37, "50.50", "50.80", "50.40", "50.70")]
    bars += [bar(9, 38 + i, "50.70", "50.90", "50.30", "50.60") for i in range(10)]
    bars += [flat(9, 48, "49.90"), bar(9, 49, "49.90", "50.60", "49.90", "50.50"),
             bar(9, 50, "50.50", "50.80", "50.40", "50.70")]
    bars += [bar(9, 51 + i, "50.70", "50.90", "50.30", "50.60") for i in range(10)]
    bars += [flat(10, 1, "49.90"), bar(10, 2, "49.90", "50.60", "49.90", "50.50"),
             bar(10, 3, "50.50", "50.80", "50.40", "50.70")]
    r = Recorder()
    k = r.run(bars)
    assert r.fills == []
    assert r.cancels == [et(9, 48), et(10, 1)]      # placed + 600 s
    assert k.ttl_expired == 2 and k.rearms == 1
    assert len(r.orders) == 2                        # third crossing ignored: blacklisted


def test_breakout_ttl_is_60s() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "50.02"),
            bar(9, 37, "50.02", "50.04", "50.00", "50.03"),
            bar(9, 38, "50.10", "50.20", "50.06", "50.15"),   # never <= 50.05
            bar(9, 39, "50.00", "50.00", "49.95", "49.99")]   # after TTL
    r = Recorder()
    r.run(bars)
    assert r.fills == [] and r.cancels == [et(9, 39)]


def test_false_breakout_rejected_then_later_crossing_trades() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "50.02"),
            bar(9, 37, "50.02", "50.04", "49.80", "49.85"),   # confirm fails
            flat(9, 38, "49.85"), bar(9, 39, "49.90", "50.10", "49.90", "50.02"),
            bar(9, 40, "50.02", "50.04", "50.00", "50.03"),
            bar(9, 41, "50.03", "50.06", "50.00", "50.05")]
    r = Recorder()
    k = r.run(bars)
    assert (et(9, 38), "CANDLE_CLOSE_REJECTED") in r.rejects
    assert k.crossings == 2 and len(r.fills) == 1


def test_crossing_during_confirmation_is_ignored() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "49.95"),
            bar(9, 37, "49.95", "50.10", "49.90", "50.02")]  # armed again + crosses, but pending
    r = Recorder()
    k = r.run(bars)
    assert k.crossings == 1


def test_relative_weakness_rejects() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "50.02"),
            bar(9, 37, "50.02", "50.04", "50.00", "50.03")]
    # stock +4.2 % from 48.00; SPY +5 % at the confirm instant -> lagging by > 0.5 %
    spy = [bar(9, 37, "420", "420", "420", "420", "SPY")]
    r = Recorder()
    k = r.run(bars, spy=spy, rs_filter=True, spy_prior_close=Decimal("400"))
    assert k.rs_rejected == 1 and r.orders == []
    r2 = Recorder()
    r2.run(bars, spy=spy, rs_filter=True, spy_prior_close=Decimal("405"))  # SPY +3.7 %
    assert len(r2.orders) == 1


def test_bearish_or_rejected_at_entry() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "50.02"),
            bar(9, 37, "50.02", "50.04", "50.00", "50.03")]
    r = Recorder()
    r.run(bars, c=cand(is_bullish=False))
    assert r.rejects == [(et(9, 38), "BEARISH_OR_DOJI")] and r.sizer_calls == []


def test_no_crossing_after_entry_cutoff() -> None:
    bars = [flat(9, 35)] + [flat(15, 29, "49.90"),
                            bar(15, 30, "49.90", "50.10", "49.90", "50.02"),
                            bar(15, 31, "50.02", "50.04", "50.00", "50.03")]
    r = Recorder()
    k = r.run(bars)
    assert k.crossings == 0 and r.orders == []


def test_confirmation_landing_on_cutoff_expires() -> None:
    bars = [flat(9, 35), bar(15, 28, "49.90", "50.10", "49.90", "50.02"),
            bar(15, 29, "50.02", "50.04", "50.00", "50.03")]
    r = Recorder()
    r.run(bars)
    assert r.orders == [] and r.sizer_calls == []


def test_sizing_rejection_leaves_symbol_armed_for_a_later_signal() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "50.02"),
            bar(9, 37, "50.02", "50.04", "50.00", "50.03")]
    r = Recorder(rejection="MAX_OPEN_POSITIONS")
    k = r.run(bars)
    assert k.sizing_rejected == 1 and (et(9, 38), "MAX_OPEN_POSITIONS") in r.rejects


def test_etf_floor_market_order_sized_at_last_plus_buffer() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.60", "49.90", "50.50"),
            bar(9, 37, "50.50", "50.80", "50.40", "50.70"),
            bar(9, 38, "50.72", "50.90", "50.60", "50.80")]
    r = Recorder()
    k = r.run(bars, c=cand(is_etf_floor=True))
    assert k.orders_etf_market == 1
    # worst = max(limit, last + (limit - OR_high)) = 50.70 + 0.05
    assert r.orders[0][1] == Decimal("50.75")
    assert r.fills[0].fill_price == Decimal("50.72")  # open, zero slippage in this ctx


def test_decisions_use_only_bars_before_decision_time() -> None:
    """Changing the decision bar (and later bars) cannot change the decision itself."""
    base = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "50.02"),
            bar(9, 37, "50.02", "50.04", "50.00", "50.03")]
    a, b = Recorder(), Recorder()
    a.run(base + [bar(9, 38, "50.04", "50.20", "50.01", "50.15")])
    b.run(base + [bar(9, 38, "40.00", "60.00", "39.00", "41.00")])
    assert a.sizer_calls == b.sizer_calls and a.orders == b.orders


# ---------------------------------------------------------------------------
# Point-in-time regime inputs
# ---------------------------------------------------------------------------


def test_spy_regime_point_in_time_and_live_window() -> None:
    days = [date(2023, 1, 1) + timedelta(days=i) for i in range(400)]
    series = [(d, 100.0 + i * 0.1) for i, d in enumerate(days)]  # rising -> above SMA
    d = date(2024, 1, 20)
    prior, below = spy_regime(series, d)
    assert prior == dict(series)[d - timedelta(days=1)] and below is False
    crash = series + [(d, 1.0)]  # a value ON the session date must not leak in
    assert spy_regime(crash, d) == (prior, below)
    falling = [(dd, 500.0 - i) for i, (dd, _) in enumerate(series)]
    assert spy_regime(falling, d)[1] is True
    # fewer than 200 closes in the 310-day window -> live leaves below=False
    assert spy_regime(falling[:150], days[149] + timedelta(days=1))[1] is False


def test_vix_stress_uses_last_two_closes_in_5_day_window() -> None:
    s = [(date(2024, 3, 1), 20.0), (date(2024, 3, 4), 21.5)]   # +7.5 %
    assert vix_stress(s, date(2024, 3, 5)) is True
    calm = [(date(2024, 3, 1), 20.0), (date(2024, 3, 4), 20.5)]
    assert vix_stress(calm, date(2024, 3, 5)) is False
    assert vix_stress(s, date(2024, 3, 12)) is False  # outside the 5-day lookback


# ---------------------------------------------------------------------------
# Production day loop: live sizing on a concurrent book
# ---------------------------------------------------------------------------


def _engine_cand(sym: str, rank: int, **kw: Any) -> Any:
    from backtest.universe import Candidate  # noqa: PLC0415
    base: dict[str, Any] = dict(
        symbol=sym, side="long", rvol=Decimal("3"), rvol_rank=rank, atr14=ATR,
        or_open=Decimal("49.20"), or_high=OR_HIGH, or_low=OR_LOW, or_close=Decimal("49.90"),
        or_volume=10_000_000, prior_close=Decimal("48.00"), is_bullish=True,
    )
    base.update(kw)
    return Candidate(**base)


def _breakout_day(sym: str) -> list[dict[str, Any]]:
    bars = [flat(9, 35, sym=sym), bar(9, 36, "49.90", "50.10", "49.90", "50.02", sym),
            bar(9, 37, "50.02", "50.04", "50.00", "50.03", sym),
            bar(9, 38, "50.04", "50.20", "50.01", "50.15", sym)]
    bars += [bar(9, 39 + i, "50.15", "50.30", "50.10", "50.20", sym) for i in range(20)]
    bars += [bar(15, 45, "51.00", "51.00", "51.00", "51.00", sym)]
    return bars


def _run_day(cfg: Any, cands: list[Any], bars: list[dict[str, Any]], **kw: Any) -> Any:
    from backtest.engine import _run_day_production  # noqa: PLC0415
    rejects: list[tuple[str, str, str]] = []
    args: dict[str, Any] = dict(
        config=cfg, d=D, candidates=cands, all_bars=bars, equity_start=Decimal("100000"),
        bear_regime=False, vix_stress_flag=False, spy_prior_close=None,
        reject=lambda s, t, r: rejects.append((s, t, r)),
    )
    args.update(kw)
    trades, counters, missing = _run_day_production(**args)
    return trades, counters, rejects


def _cfg(**params: Any) -> Any:
    cfg = production(start=D, end=D)
    zero = CostModel(commission_per_share=Decimal("0"), commission_min_per_order=Decimal("0"),
                     sec_fee_rate=Decimal("0"), taf_per_share_sold=Decimal("0"),
                     taf_max_per_trade=Decimal("0"), slippage_ticks_entry=0,
                     slippage_ticks_exit=0)
    return replace(cfg, params=replace(cfg.params, **params), costs=zero)


def test_production_day_sizes_like_live_allocate_from_entry_limit() -> None:
    from app.research.orb_portfolio import allocate  # noqa: PLC0415
    trades, _, _ = _run_day(_cfg(), [_engine_cand("AAA", 1)], _breakout_day("AAA"))
    assert len(trades) == 1
    t = trades[0]
    live = allocate(equity=Decimal("100000"), cash_free=Decimal("100000"),
                    open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"),
                    gross_used_usd=Decimal("0"), worst_entry_price=LIMIT,
                    stop_price=OR_LOW, or_volume=10_000_000)
    assert t.qty == live.quantity
    assert t.exit_reason == "EOD" and t.exit_price == "51.00"
    assert t.entry_type == "breakout" and t.entry_price == "50.04"


def test_production_day_book_is_concurrent() -> None:
    """Two simultaneous signals: the second is sized against the first's open risk and
    notional (live reads them from orb_positions), so q_portfolio binds."""
    cfg = _cfg(max_portfolio_risk=Decimal("0.004"))  # room for 1.6 trades of 0.25 %
    bars = _breakout_day("AAA") + _breakout_day("BBB")
    trades, _, _ = _run_day(cfg, [_engine_cand("AAA", 1), _engine_cand("BBB", 2)], bars)
    assert [t.symbol for t in trades] == ["AAA", "BBB"]
    assert trades[1].qty < trades[0].qty and trades[1].binding_constraint == "q_portfolio"


def test_production_day_bear_regime_uses_live_compute_entry_size() -> None:
    from app.orb_entry import compute_entry_size  # noqa: PLC0415
    base, _, _ = _run_day(_cfg(), [_engine_cand("AAA", 1)], _breakout_day("AAA"))
    bear, _, _ = _run_day(_cfg(), [_engine_cand("AAA", 1)], _breakout_day("AAA"),
                          bear_regime=True, vix_stress_flag=True)
    q = base[0].qty
    es = compute_entry_size(
        base_qty=q, base_planned_risk=(LIMIT - OR_LOW) * q, risk_budget=None,
        gate_active=False, intel_tier="unranked", spy_below_sma200=True, vix_stress=True,
        agi_direction_multiplier=1.0, agi_tail_multiplier=1.0, predicted_return_pct=None,
        intel_model_tier="", open_positions=0, max_open_positions=20,
    )
    assert bear[0].qty == es.quantity == q // 2  # min'd, not multiplied


def test_production_day_max_open_positions() -> None:
    bars = _breakout_day("AAA") + _breakout_day("BBB")
    trades, counters, rejects = _run_day(
        _cfg(max_open_positions=1), [_engine_cand("AAA", 1), _engine_cand("BBB", 2)], bars)
    assert [t.symbol for t in trades] == ["AAA"]
    assert ("BBB", "MAX_OPEN_POSITIONS") in {(s, r) for s, _, r in rejects}


def test_production_day_missing_bars_counted() -> None:
    trades, _, rejects = _run_day(_cfg(), [_engine_cand("NOPE", 1)], _breakout_day("AAA"))
    assert trades == [] and rejects[0][2] == "MISSING_BARS"


@pytest.mark.parametrize("d,event", [
    (date(2022, 6, 15), "FOMC_ANNOUNCEMENT_DAY"),
    (date(2022, 9, 13), "CPI_RELEASE_DAY"),
    (date(2022, 7, 8), "NFP_RELEASE_DAY"),
])
def test_engine_blackout_uses_historical_dates(d: date, event: str) -> None:
    from backtest.macro_calendar import macro_blackout_event  # noqa: PLC0415
    assert macro_blackout_event(d) == event


# ---------------------------------------------------------------------------
# Intra-bar ambiguity: ambiguity_mode = conservative | optimistic
# ---------------------------------------------------------------------------


def test_bar_crossing_and_confirm_price_modes() -> None:
    from backtest.live_entry import bar_crossing, confirm_price  # noqa: PLC0415
    H = OR_HIGH
    amb = (False, Decimal("50.10"), Decimal("49.95"), Decimal("49.98"), H)
    assert bar_crossing(*amb) == (False, True)
    assert bar_crossing(*amb, "conservative") == (False, True)
    assert bar_crossing(*amb, "optimistic") == (True, True)
    # certain outcomes are mode-independent
    for args in [(True, Decimal("50.10"), Decimal("49.90"), Decimal("49.95"), H),
                 (False, Decimal("50.10"), Decimal("49.95"), Decimal("50.02"), H),
                 (False, Decimal("50.10"), Decimal("50.01"), Decimal("50.05"), H),
                 (True, Decimal("49.99"), Decimal("49.90"), Decimal("49.95"), H)]:
        assert bar_crossing(*args, "conservative") == bar_crossing(*args, "optimistic")
    # open above, close at/below: conservative rejects on the close, optimistic passes
    assert confirm_price(Decimal("50.03"), Decimal("49.98"), H) == (Decimal("49.98"), True)
    assert confirm_price(Decimal("50.03"), Decimal("49.98"), H, "optimistic") == (
        Decimal("50.03"), True)
    # open at/below, close above: both pass on the close
    for mode in ("conservative", "optimistic"):
        assert confirm_price(Decimal("49.98"), Decimal("50.03"), H, mode) == (
            Decimal("50.03"), True)
        assert confirm_price(Decimal("50.01"), Decimal("50.03"), H, mode) == (
            Decimal("50.03"), False)


def test_ambiguous_crossing_conservative_waits_optimistic_crosses() -> None:
    bars = [bar(9, 35, "50.02", "50.03", "50.01", "50.02"),   # opens above: not armed
            bar(9, 36, "50.02", "50.10", "49.95", "49.98"),   # ambiguous crossing
            bar(9, 37, "50.02", "50.04", "50.01", "50.03"),   # certain crossing when armed
            bar(9, 38, "50.03", "50.04", "50.02", "50.03"),
            bar(9, 39, "50.03", "50.04", "50.02", "50.03"),
            bar(9, 40, "50.03", "50.04", "50.02", "50.03")]
    cons, opt = Recorder(), Recorder()
    kc = cons.run(bars)
    ko = opt.run(bars, ambiguity_mode="optimistic")
    assert (kc.cross_ambiguous, kc.cross_ambiguous_resolved_true, kc.crossings) == (1, 0, 1)
    assert (ko.cross_ambiguous, ko.cross_ambiguous_resolved_true, ko.crossings) == (1, 1, 1)
    assert cons.orders[0][0] == et(9, 39)   # signal 09:37 (the certain crossing)
    assert opt.orders[0][0] == et(9, 38)    # signal 09:36 (ambiguous taken as a crossing)


def test_ambiguous_confirm_conservative_rejects_optimistic_enters() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "50.02"),   # certain crossing
            bar(9, 37, "50.03", "50.04", "49.95", "49.98"),               # ambiguous confirm
            bar(9, 38, "49.98", "49.99", "49.90", "49.95"),
            bar(9, 39, "49.95", "49.99", "49.90", "49.95")]
    cons, opt = Recorder(), Recorder()
    kc = cons.run(bars)
    ko = opt.run(bars, ambiguity_mode="optimistic")
    assert (kc.confirm_ambiguous, kc.confirm_ambiguous_resolved_true) == (1, 0)
    assert cons.orders == [] and (et(9, 38), "CANDLE_CLOSE_REJECTED") in cons.rejects
    assert (ko.confirm_ambiguous, ko.confirm_ambiguous_resolved_true) == (1, 1)
    assert opt.orders[0][0] == et(9, 38) and ko.orders_breakout == 1
    assert opt.fills[0].fill_price == Decimal("49.98") and opt.fills[0].confirm_ambiguous


def test_unambiguous_day_identical_in_both_modes() -> None:
    bars = _breakout_day("XYZ")
    cons, opt = Recorder(), Recorder()
    kc = cons.run(bars)
    ko = opt.run(bars, ambiguity_mode="optimistic")
    assert vars(kc) == vars(ko)
    assert cons.orders == opt.orders and cons.rejects == opt.rejects
    assert [(f.fill_price, f.fill_bar["ts"]) for f in cons.fills] == [
        (f.fill_price, f.fill_bar["ts"]) for f in opt.fills]


def test_unknown_ambiguity_mode_rejected() -> None:
    with pytest.raises(ValueError, match="ambiguity_mode"):
        Recorder().run([flat(9, 35)], ambiguity_mode="median")


def test_production_day_passes_ambiguity_mode_to_entry_model() -> None:
    sym = "AAA"
    bars = [flat(9, 35, sym=sym), bar(9, 36, "49.90", "50.10", "49.90", "50.02", sym),
            bar(9, 37, "50.03", "50.04", "49.95", "49.98", sym)]
    bars += [bar(9, 38 + i, "49.98", "49.99", "49.90", "49.95", sym) for i in range(5)]
    bars += [bar(15, 45, "49.50", "49.50", "49.50", "49.50", sym)]
    assert production().params.ambiguity_mode == "conservative"
    tc, kc, _ = _run_day(_cfg(), [_engine_cand(sym, 1)], bars)
    to, ko, _ = _run_day(_cfg(ambiguity_mode="optimistic"), [_engine_cand(sym, 1)], bars)
    assert tc == [] and kc.confirm_ambiguous_resolved_true == 0
    assert len(to) == 1 and ko.confirm_ambiguous_resolved_true == 1


# ---------------------------------------------------------------------------
# Contract v1.6 brackets on the production path: fill_mode, 09:35:30 arming (amb),
# daily-loss flatten (modelled; its intra-bar mark bracketed by exit_order), agi_sizing
# ---------------------------------------------------------------------------


def test_limit_entry_touch_fills_through_does_not() -> None:
    bars = [flat(9, 35), bar(9, 36, "49.90", "50.10", "49.90", "50.02"),
            bar(9, 37, "50.02", "50.04", "50.00", "50.03"),
            bar(9, 38, "50.10", "50.20", "50.05", "50.15"),   # low == limit: a touch
            bar(9, 39, "50.15", "50.20", "50.10", "50.15")]
    touch, thru = Recorder(), Recorder()
    touch.run(bars)
    k = thru.run(bars, fill_mode="through")
    assert touch.fills[0].fill_price == LIMIT
    assert thru.fills == [] and k.ttl_expired == 1


def test_first_bar_crossing_is_an_ambiguity_of_the_0935_30_arming() -> None:
    """A crossing inside the 09:35 bar may precede the 09:35:30 arming: optimistic counts
    it, conservative starts the detector at 09:36 from the 09:35 close."""
    bars = [bar(9, 35, "49.90", "50.10", "49.90", "50.05"),
            bar(9, 36, "50.05", "50.10", "50.04", "50.06"),
            bar(9, 37, "50.06", "50.10", "50.04", "50.06"),
            bar(9, 38, "50.06", "50.10", "50.04", "50.06")]
    cons, opt = Recorder(), Recorder()
    kc = cons.run(bars)
    ko = opt.run(bars, ambiguity_mode="optimistic")
    assert kc.crossings == 0 and cons.orders == []
    assert ko.crossings == 1 and opt.orders[0][0] == et(9, 37)
    # a dip back below OR_high re-arms the conservative detector from 09:36 on
    rearm = [bar(9, 35, "49.90", "50.10", "49.90", "49.95"),
             bar(9, 36, "49.95", "50.10", "49.94", "50.06"),
             bar(9, 37, "50.06", "50.10", "50.04", "50.06"),
             bar(9, 38, "50.06", "50.10", "50.04", "50.06")]
    cons2 = Recorder()
    assert cons2.run(rearm).crossings == 1 and cons2.orders[0][0] == et(9, 38)


def _loss_day(*syms: str) -> list[dict[str, Any]]:
    """Breakout fill at 50.04 (09:38), a 10:00 wick down to 49.10 closing at 49.90, then
    flat at 49.90 until a 15:45 rally to 51.00."""
    out: list[dict[str, Any]] = []
    for s in syms:
        out += [flat(9, 35, sym=s), bar(9, 36, "49.90", "50.10", "49.90", "50.02", s),
                bar(9, 37, "50.02", "50.04", "50.00", "50.03", s),
                bar(9, 38, "50.04", "50.20", "50.01", "50.15", s)]
        out += [flat(9, 39 + i, "50.10", s) for i in range(21)]
        out += [bar(10, 0, "50.00", "50.00", "49.10", "49.90", s)]
        out += [flat(10, 1 + i, "49.90", s) for i in range(10)]
        out += [bar(15, 45, "51.00", "51.00", "51.00", "51.00", s)]
    return out


def _late_retest(sym: str) -> list[dict[str, Any]]:
    """Signals at 09:55, rests a retest limit from 09:57, pulls back to it at 10:03."""
    out = [flat(9, 35 + i, sym=sym) for i in range(20)]
    out += [bar(9, 55, "49.90", "50.60", "49.90", "50.50", sym),
            bar(9, 56, "50.50", "50.80", "50.40", "50.70", sym)]
    out += [flat(9, 57 + i, "50.70", sym) for i in range(6)]
    out += [bar(10, 3, "50.30", "50.30", "49.95", "50.00", sym)]
    out += [bar(15, 45, "51.00", "51.00", "51.00", "51.00", sym)]
    return out


def test_production_preset_daily_loss_limit_is_the_live_setting() -> None:
    from app.config import Settings  # noqa: PLC0415
    live = str(Settings.model_fields["ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD"].default)
    expected = None if live.upper() == "NONE" else abs(Decimal(live))
    assert production().params.daily_loss_limit_usd == expected


def test_daily_loss_flatten_at_bar_low_mark_stop_first() -> None:
    """Two 199-share positions: at the 10:00 low (49.10) the session P&L is about -$374 <=
    -$300 -> breach at the 10:01 boundary: both sold at the 10:01 open, the resting CCC
    retest order is cancelled before its 10:03 fill, nothing trades afterwards."""
    cfg = _cfg(daily_loss_limit_usd=Decimal("300"))
    cands = [_engine_cand("AAA", 1), _engine_cand("BBB", 2), _engine_cand("CCC", 3)]
    trades, _, rejects = _run_day(cfg, cands, _loss_day("AAA", "BBB") + _late_retest("CCC"))
    assert [t.symbol for t in trades] == ["AAA", "BBB"]
    for t in trades:
        assert t.exit_reason == "DAILY_LOSS_FLATTEN" and t.exit_price == "49.90"
        assert t.exit_time.startswith("2024-03-05T15:01")
    assert ("CCC", "DAILY_LOSS_FLATTEN_CANCELLED") in {(s, r) for s, _, r in rejects}


def test_daily_loss_flatten_not_triggered_at_bar_high_mark_target_first() -> None:
    cfg = _cfg(daily_loss_limit_usd=Decimal("300"), exit_order="target_first")
    cands = [_engine_cand("AAA", 1), _engine_cand("BBB", 2), _engine_cand("CCC", 3)]
    trades, _, _ = _run_day(cfg, cands, _loss_day("AAA", "BBB") + _late_retest("CCC"))
    assert [t.symbol for t in trades] == ["AAA", "BBB", "CCC"]
    assert {t.exit_reason for t in trades} == {"EOD"}


def test_daily_loss_breach_blocks_later_entries() -> None:
    """A realized loss past the limit: the later signal is refused like live's gate."""
    cfg = _cfg(daily_loss_limit_usd=Decimal("150"))
    stop_out = [flat(9, 35, sym="AAA"), bar(9, 36, "49.90", "50.10", "49.90", "50.02", "AAA"),
                bar(9, 37, "50.02", "50.04", "50.00", "50.03", "AAA"),
                bar(9, 38, "50.04", "50.20", "50.01", "50.15", "AAA"),
                bar(9, 39, "50.00", "50.00", "48.90", "48.95", "AAA")]  # stopped at 49.00
    trades, _, rejects = _run_day(cfg, [_engine_cand("AAA", 1), _engine_cand("CCC", 2)],
                                  stop_out + _late_retest("CCC"))
    assert [t.symbol for t in trades] == ["AAA"] and trades[0].exit_reason == "STOP"
    assert ("CCC", "DAILY_LOSS_LIMIT_REACHED") in {(s, r) for s, _, r in rejects}


def test_no_limit_means_no_flatten() -> None:
    cfg = _cfg(daily_loss_limit_usd=None)
    trades, _, _ = _run_day(cfg, [_engine_cand("AAA", 1), _engine_cand("BBB", 2)],
                            _loss_day("AAA", "BBB"))
    assert {t.exit_reason for t in trades} == {"EOD"}


def test_agi_sizing_max_haircut_uses_live_compute_entry_size() -> None:
    from app.orb_entry import compute_entry_size  # noqa: PLC0415
    base, _, _ = _run_day(_cfg(), [_engine_cand("AAA", 1)], _breakout_day("AAA"))
    cut, _, _ = _run_day(_cfg(agi_sizing="max_haircut"), [_engine_cand("AAA", 1)],
                         _breakout_day("AAA"))
    q = base[0].qty
    es = compute_entry_size(
        base_qty=q, base_planned_risk=(LIMIT - OR_LOW) * q, risk_budget=None,
        # max_haircut = the smallest live size: doubtful tier (×0.5) + regime floor (×0.5)
        gate_active=True, intel_tier="doubtful", spy_below_sma200=False, vix_stress=False,
        agi_direction_multiplier=0.5, agi_tail_multiplier=0.5, predicted_return_pct=None,
        intel_model_tier="deterministic", open_positions=0, max_open_positions=20,
    )
    assert cut[0].qty == es.quantity == (q // 2) // 2
    with pytest.raises(ValueError, match="agi_sizing"):
        _run_day(_cfg(agi_sizing="half"), [_engine_cand("AAA", 1)], _breakout_day("AAA"))


def test_production_day_fill_mode_reaches_entry_and_target() -> None:
    sym = "AAA"
    bars = [flat(9, 35, sym=sym), bar(9, 36, "49.90", "50.10", "49.90", "50.02", sym),
            bar(9, 37, "50.02", "50.04", "50.00", "50.03", sym),
            bar(9, 38, "50.10", "50.20", "50.05", "50.15", sym),   # touches the limit
            bar(9, 39, "50.15", "50.20", "50.10", "50.15", sym),
            bar(15, 45, "51.00", "51.00", "51.00", "51.00", sym)]
    touch, _, _ = _run_day(_cfg(), [_engine_cand(sym, 1)], bars)
    thru, _, _ = _run_day(_cfg(fill_mode="through"), [_engine_cand(sym, 1)], bars)
    assert len(touch) == 1 and thru == []
