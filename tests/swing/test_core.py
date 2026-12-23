"""ALT-SWING-01 pure rule core: indicators, signals, sizing and exits (no I/O)."""

from __future__ import annotations

import math
from decimal import Decimal

import pytest

from app.swing import exits, signals, sizing
from app.swing import indicators as ind
from app.swing.rules import S1, S2, VARIANTS, SwingRules
from app.swing.signals import Bars


def _bars(closes: list[float], *, spread: float = 0.01, volume: float = 1_000_000.0,
          raw_close: float | None = None) -> Bars:
    return Bars(
        open=closes,
        high=[c * (1 + spread) for c in closes],
        low=[c * (1 - spread) for c in closes],
        close=closes,
        volume=[volume] * len(closes),
        raw_close=closes[-1] if raw_close is None else raw_close,
    )


def _trend(n: int = 300, start: float = 50.0, daily: float = 0.002) -> list[float]:
    return [start * (1 + daily) ** i for i in range(n)]


# ── rules ─────────────────────────────────────────────────────────────────────

def test_min_bars_matches_amendment_and_variants_differ() -> None:
    assert S1.min_bars == 253
    assert S2.min_bars == 253
    assert S1.digest() != S2.digest()
    assert S1.digest() == SwingRules(name="S1", trail_sma=50).digest()  # stable
    assert [v.name for v in VARIANTS] == ["S1", "S2"]


# ── indicators ────────────────────────────────────────────────────────────────

def test_sma_and_lag() -> None:
    vals = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert ind.sma(vals, 2) == 4.5
    assert ind.sma(vals, 2, lag=1) == 3.5
    assert ind.sma(vals, 6) is None
    assert ind.sma(vals, 5, lag=1) is None


def test_atr_uses_previous_close_gaps() -> None:
    highs, lows, closes = [10.0, 11.0, 15.0], [9.0, 10.0, 14.0], [10.0, 10.5, 14.5]
    # TR2 = max(1, |11-10|, |10-10|) = 1 ; TR3 = max(1, |15-10.5|, |14-10.5|) = 4.5
    assert ind.atr(highs, lows, closes, 2) == pytest.approx(2.75)
    assert ind.atr(highs, lows, closes, 3) is None


def test_regression_score_exact_exponential_trend() -> None:
    closes = [100 * math.exp(0.001 * t) for t in range(90)]
    assert ind.regression_score(closes, 90) == pytest.approx(math.exp(0.252) - 1, rel=1e-9)
    assert ind.regression_score([100.0] * 90, 90) == 0.0
    assert ind.regression_score([100.0, -1.0, 100.0], 3) is None


def test_max_abs_move_and_dollar_volume() -> None:
    assert ind.max_abs_move([100.0, 110.0, 99.0], 2) == pytest.approx(0.1)
    assert ind.max_abs_move([100.0, 110.0], 2) is None
    assert ind.avg_dollar_volume([10.0, 20.0], [1.0, 3.0], 2) == 35.0


# ── signals ───────────────────────────────────────────────────────────────────

def test_trend_template_accepts_steady_uptrend_and_rejects_downtrend() -> None:
    assert signals.passes_trend_template(_bars(_trend()), S1)
    assert not signals.passes_trend_template(_bars(_trend()[::-1]), S1)


def test_trend_template_needs_full_history() -> None:
    assert not signals.passes_trend_template(_bars(_trend(n=219)), S1)


def test_trend_template_rejects_deep_pullback_from_high() -> None:
    closes = _trend(n=300)
    closes[-1] = closes[-1] * 0.7   # far below the 252-day high
    assert not signals.passes_trend_template(_bars(closes), S1)


def test_liquidity_filters_price_volume_and_history() -> None:
    closes = _trend()
    assert signals.liquidity(_bars(closes, volume=1_000_000), S1) is not None
    assert signals.liquidity(_bars(closes, volume=10), S1) is None
    assert signals.liquidity(_bars(closes, raw_close=9.99), S1) is None   # unadjusted price
    assert signals.liquidity(_bars(closes[:252], volume=1_000_000), S1) is None


def test_select_universe_ranks_by_liquidity_and_excludes_allocator_symbols() -> None:
    rules = SwingRules(universe_size=2)
    adv = {"AAA": 3.0, "BBB": 2.0, "CCC": 2.0, "IVV": 99.0}
    assert signals.select_universe(adv, rules) == frozenset({"AAA", "BBB"})


def test_rank_score_rejects_big_daily_move() -> None:
    closes = _trend(n=300)
    assert signals.rank_score(_bars(closes), S1) is not None
    closes[-10] = closes[-11] * 1.2
    assert signals.rank_score(_bars(closes), S1) is None


def test_rank_orders_by_score_then_symbol() -> None:
    assert signals.rank({"B": 1.0, "A": 1.0, "C": 2.0}) == {"C": 1, "A": 2, "B": 3}


def test_regime_entries_and_force_exit() -> None:
    up = [100.0] * 199 + [110.0]
    assert signals.regime(up, S1) == signals.Regime(entries_allowed=True, force_exit=False)
    crash = [100.0] * 199 + [90.0]
    assert signals.regime(crash, S1) == signals.Regime(entries_allowed=False, force_exit=True)
    mild = [100.0] * 199 + [99.0]   # below SMA200 but above 0.97 × SMA200
    assert signals.regime(mild, S1) == signals.Regime(entries_allowed=False, force_exit=False)
    assert signals.regime([100.0] * 10, S1) == signals.Regime(False, False)


@pytest.mark.parametrize(("sessions", "blocked"), [(None, False), (0, False), (1, True),
                                                   (2, True), (3, False)])
def test_split_block(sessions: int | None, blocked: bool) -> None:
    assert signals.split_blocked(sessions, S1) is blocked


# ── sizing ────────────────────────────────────────────────────────────────────

def test_planned_shares_by_risk_cap_and_cash() -> None:
    eq = Decimal(100_000)
    # risk: 750 / (2 × 1.0) = 375 shares ; cap: 12_000 / 102 = 117 → cap binds
    assert sizing.planned_shares(eq, eq, atr=1.0, close=100.0, cash=eq, rules=S1) == 117
    # wide ATR: risk 750 / (2 × 10) = 37 shares binds
    assert sizing.planned_shares(eq, eq, atr=10.0, close=100.0, cash=eq, rules=S1) == 37
    # cash: 1_020 / 102 = 10
    assert sizing.planned_shares(eq, eq, atr=10.0, close=100.0, cash=Decimal(1020), rules=S1) == 10
    assert sizing.planned_shares(eq, eq, atr=0.0, close=100.0, cash=eq, rules=S1) == 0


def test_drawdown_throttle_halves_risk() -> None:
    assert sizing.risk_fraction(Decimal(93), Decimal(100), S1) == S1.risk_frac
    assert sizing.risk_fraction(Decimal(91), Decimal(100), S1) == S1.throttle_risk_frac
    full = sizing.planned_shares(Decimal(91_000), Decimal(91_000), 10.0, 100.0, Decimal(91_000), S1)
    half = sizing.planned_shares(Decimal(91_000), Decimal(100_000), 10.0, 100.0, Decimal(91_000), S1)
    assert half == full // 2


def test_affordable_shares_cuts_to_cash_including_cost() -> None:
    assert sizing.affordable_shares(10, Decimal(100), Decimal(1000), Decimal("0.0015")) == 9
    assert sizing.affordable_shares(5, Decimal(100), Decimal(1000), Decimal("0.0015")) == 5
    assert sizing.affordable_shares(5, Decimal(100), Decimal(0), Decimal("0.0015")) == 0


# ── exits ─────────────────────────────────────────────────────────────────────

def test_entry_fill_is_limit_on_open() -> None:
    limit = exits.entry_limit(100.0, S1)
    assert limit == pytest.approx(102.0)
    assert exits.entry_fill(101.0, limit) == 101.0
    assert exits.entry_fill(103.0, limit) is None


def test_stop_fill_resolves_open_first() -> None:
    assert exits.stop_fill(open_price=90.0, low=85.0, stop=95.0) == 90.0   # gap through
    assert exits.stop_fill(open_price=100.0, low=94.0, stop=95.0) == 95.0
    assert exits.stop_fill(open_price=100.0, low=96.0, stop=95.0) is None


def test_stop_never_lowered_and_raised_to_breakeven() -> None:
    stop = exits.initial_stop(100.0, 2.0, S1)
    assert stop == 96.0
    assert exits.raised_stop(stop, 100.0, 2.0, close=105.0, rules=S1) == 96.0
    assert exits.raised_stop(stop, 100.0, 2.0, close=106.0, rules=S1) == 100.0
    assert exits.raised_stop(101.0, 100.0, 2.0, close=106.0, rules=S1) == 101.0


def test_review_exit_order_trail_rank_template() -> None:
    up = _bars(_trend())
    assert exits.review_exit(up, 5, True, True, S1) is None
    assert exits.review_exit(up, 101, True, True, S1) is exits.ExitReason.RANK
    assert exits.review_exit(up, None, True, True, S1) is exits.ExitReason.RANK
    assert exits.review_exit(up, 5, False, True, S1) is None          # one failed review
    assert exits.review_exit(up, 5, False, False, S1) is exits.ExitReason.TEMPLATE
    down = _bars(_trend()[::-1])
    assert exits.review_exit(down, 5, True, True, S1) is exits.ExitReason.TRAIL
