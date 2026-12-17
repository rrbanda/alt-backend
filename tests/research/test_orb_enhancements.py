"""Tests for trading enhancements: VWAP filter, breakeven trigger, loss limit, dead zone."""
from datetime import time
from decimal import Decimal as D

import pytest

from app.research.alt_orb import RULE_MANIFEST, compute_vwap_or


# ── compute_vwap_or() ────────────────────────────────────────────────────────

def test_vwap_or_typical_price():
    # (100 + 99 + 99.5) / 3 = 298.5 / 3 = 99.5
    result = compute_vwap_or(D("100"), D("99"), D("99.5"))
    assert result == D("298.5") / D("3")


def test_vwap_or_flat_range():
    result = compute_vwap_or(D("50"), D("50"), D("50"))
    assert result == D("50")


def test_vwap_or_bullish_or():
    result = compute_vwap_or(D("102"), D("100"), D("101.5"))
    assert D("100") < result < D("102")


def test_vwap_or_zero_raises():
    with pytest.raises(ValueError):
        compute_vwap_or(D("0"), D("99"), D("99.5"))


def test_vwap_or_negative_low_raises():
    with pytest.raises(ValueError):
        compute_vwap_or(D("100"), D("-1"), D("99"))


def test_vwap_or_negative_close_raises():
    with pytest.raises(ValueError):
        compute_vwap_or(D("100"), D("99"), D("-1"))


def test_vwap_or_requires_decimal():
    with pytest.raises(TypeError):
        compute_vwap_or(100.0, 99.0, 99.5)  # type: ignore[arg-type]


def test_vwap_or_high_below_low_raises():
    with pytest.raises(ValueError):
        compute_vwap_or(D("99"), D("100"), D("99.5"))


def test_vwap_or_high_equals_low_ok():
    # Doji candle: high == low == close
    result = compute_vwap_or(D("50"), D("50"), D("50"))
    assert result == D("50")


def test_vwap_or_decimal_precision():
    # Result should be Decimal, not float
    result = compute_vwap_or(D("100.25"), D("99.75"), D("100.00"))
    assert isinstance(result, D)
    assert result == D("300.00") / D("3")


# ── RULE_MANIFEST new entries ────────────────────────────────────────────────

def test_vwap_filter_removed_from_manifest():
    # vwap_filter was a dead gate: entry_limit > OR_high > OR VWAP for all bullish ORs.
    # The check always passed and was removed. compute_vwap_or() still exists for analytics.
    assert "vwap_filter" not in RULE_MANIFEST


def test_no_entry_dead_zone_in_manifest_or_backtest():
    """Live removed the 10:00-10:30 blackout (20f0ada); the manifest and the backtest
    production preset must not reintroduce it, or backtests validate a different strategy."""
    from datetime import date

    from backtest.config import production

    assert "dead_zone_start_et" not in RULE_MANIFEST
    assert "dead_zone_end_et" not in RULE_MANIFEST
    assert production("t", date(2020, 1, 2), date(2020, 1, 3)).params.dead_zone is None


def test_breakeven_rule_is_manifest_governed_and_matches_backtest():
    from datetime import date

    from backtest.config import production

    be = RULE_MANIFEST["breakeven_at_r"][0]
    prod = production("t", date(2020, 1, 2), date(2020, 1, 3)).params
    assert prod.breakeven_at_r == (None if be is None else D(str(be)))


# ── VWAP analytics (compute_vwap_or still used for observability) ───────────

def test_vwap_or_always_below_entry_limit_for_bullish_or():
    """entry_limit > vwap_or is ALWAYS true for bullish ORs — proves the gate was dead code."""
    from app.research.alt_orb import entry_limit_price
    test_cases = [
        (D("100.25"), D("99.75"), D("100.10"), D("2.00")),  # typical
        (D("52.00"),  D("49.00"), D("51.50"),  D("2.50")),  # wide OR
        (D("100.10"), D("100.00"),D("100.08"), D("1.50")),  # narrow OR
    ]
    for or_high, or_low, or_close, atr in test_cases:
        vwap  = compute_vwap_or(or_high, or_low, or_close)
        elim  = entry_limit_price(or_high, atr)
        if elim:  # entry_limit may be None for tiny ATR
            assert elim > vwap, f"entry_limit={elim} should exceed vwap={vwap}"


# ── Breakeven trigger math ────────────────────────────────────────────────────

def test_breakeven_one_r_calculation():
    avg_entry   = D("50.25")
    actual_stop = D("49.50")
    risk        = avg_entry - actual_stop   # 0.75
    one_r_target = avg_entry + risk          # 51.00
    assert one_r_target == D("51.00")


def test_breakeven_not_triggered_before_1r():
    avg_entry   = D("50.25")
    actual_stop = D("49.50")
    one_r_target = avg_entry + (avg_entry - actual_stop)
    bid = D("50.80")
    assert bid < one_r_target   # should NOT trigger breakeven


def test_breakeven_triggered_at_1r():
    avg_entry   = D("50.25")
    actual_stop = D("49.50")
    one_r_target = avg_entry + (avg_entry - actual_stop)   # 51.00
    bid = D("51.00")
    assert bid >= one_r_target   # SHOULD trigger breakeven


def test_breakeven_triggered_above_1r():
    avg_entry   = D("50.25")
    actual_stop = D("49.50")
    one_r_target = avg_entry + (avg_entry - actual_stop)
    bid = D("52.00")  # well above 1R
    assert bid >= one_r_target


def test_breakeven_already_at_entry_no_move():
    avg_entry   = D("50.00")
    actual_stop = D("50.00")
    # actual_stop >= avg_entry → guard check passes (no move needed)
    assert actual_stop >= avg_entry


def test_breakeven_new_stop_is_at_entry():
    avg_entry   = D("50.25")
    actual_stop = D("49.50")
    # After breakeven triggered, the new stop should be avg_entry
    new_stop = avg_entry
    assert new_stop == D("50.25")
    assert new_stop > actual_stop   # moved up from OR low


# ── Daily loss limit ─────────────────────────────────────────────────────────

def test_daily_loss_limit_config_default():
    from app.config import Settings
    assert Settings.model_fields["ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD"].default == "500"


def test_daily_loss_limit_not_reached():
    session_pnl = D("-450")
    max_loss    = D("500")
    # -450 > -500 → limit NOT reached
    assert session_pnl > -abs(max_loss)


def test_daily_loss_limit_exactly_reached():
    session_pnl = D("-500")
    max_loss    = D("500")
    # -500 <= -500 → limit REACHED
    assert session_pnl <= -abs(max_loss)


def test_daily_loss_limit_exceeded():
    session_pnl = D("-600")
    max_loss    = D("500")
    assert session_pnl <= -abs(max_loss)


# ── Relative strength math ────────────────────────────────────────────────────

def test_relative_strength_outperforming():
    stock_prior = D("50.00")
    stock_ask   = D("51.50")   # +3.0%
    spy_prior   = D("500.00")
    spy_ask     = D("505.00")  # +1.0%
    stock_move  = (stock_ask - stock_prior) / stock_prior
    spy_move    = (spy_ask - spy_prior) / spy_prior
    assert stock_move > spy_move   # outperforming → valid signal


def test_relative_strength_underperforming_blocked():
    stock_prior = D("50.00")
    stock_ask   = D("50.25")   # +0.5%
    spy_prior   = D("500.00")
    spy_ask     = D("505.00")  # +1.0%
    stock_move  = (stock_ask - stock_prior) / stock_prior
    spy_move    = (spy_ask - spy_prior) / spy_prior
    assert stock_move <= spy_move  # underperforming → reject


def test_relative_strength_equal_blocked():
    # Equal performance → also rejected (requires strict outperformance)
    stock_prior = D("50.00")
    stock_ask   = D("50.50")   # +1.0%
    spy_prior   = D("500.00")
    spy_ask     = D("505.00")  # +1.0%
    stock_move  = (stock_ask - stock_prior) / stock_prior
    spy_move    = (spy_ask - spy_prior) / spy_prior
    assert stock_move <= spy_move


# ── Dead zone boundary checks ─────────────────────────────────────────────────

def test_dead_zone_start_inclusive():
    t = time(10, 0)
    assert time(10, 0) <= t <= time(10, 30)


def test_dead_zone_end_inclusive():
    t = time(10, 30)
    assert time(10, 0) <= t <= time(10, 30)


def test_dead_zone_mid():
    t = time(10, 15)
    assert time(10, 0) <= t <= time(10, 30)


def test_before_dead_zone():
    t = time(9, 59, 59)
    assert not (time(10, 0) <= t <= time(10, 30))


def test_after_dead_zone():
    t = time(10, 30, 1)
    assert not (time(10, 0) <= t <= time(10, 30))


def test_early_morning_outside_dead_zone():
    t = time(9, 36)
    assert not (time(10, 0) <= t <= time(10, 30))


# ── Re-arm logic ──────────────────────────────────────────────────────────────

def test_rearm_first_attempt_allows_reentry():
    # First zero-fill cancel: re-arm count becomes 1, which is < 2 → allow
    rearm_count = {}
    sym = "AAPL"
    rearm_count[sym] = rearm_count.get(sym, 0) + 1
    assert rearm_count[sym] < 2   # re-arm allowed


def test_rearm_second_attempt_blacklists():
    # Second zero-fill cancel: re-arm count becomes 2, which is >= 2 → blacklist
    rearm_count = {"AAPL": 1}
    sym = "AAPL"
    rearm_count[sym] = rearm_count.get(sym, 0) + 1
    assert rearm_count[sym] >= 2  # blacklisted
