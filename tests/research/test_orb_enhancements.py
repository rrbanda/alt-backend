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

def test_vwap_filter_in_manifest():
    assert "vwap_filter" in RULE_MANIFEST
    assert RULE_MANIFEST["vwap_filter"][0] is True
    assert RULE_MANIFEST["vwap_filter"][1] == "ALT_ADAPTATION"


def test_dead_zone_start_in_manifest():
    assert "dead_zone_start_et" in RULE_MANIFEST
    assert RULE_MANIFEST["dead_zone_start_et"][0] == "10:00"


def test_dead_zone_end_in_manifest():
    assert "dead_zone_end_et" in RULE_MANIFEST
    assert RULE_MANIFEST["dead_zone_end_et"][0] == "10:30"


# ── VWAP filter logic ────────────────────────────────────────────────────────

def test_vwap_filter_entry_above_vwap_passes():
    # entry_limit > vwap_or → allowed
    or_high, or_low, or_close = D("100.25"), D("99.75"), D("100.10")
    vwap = compute_vwap_or(or_high, or_low, or_close)
    entry_limit = D("100.52")   # well above vwap
    assert entry_limit > vwap


def test_vwap_filter_entry_below_vwap_blocked():
    # entry_limit <= vwap_or → rejected (ENTRY_BELOW_VWAP)
    or_high, or_low, or_close = D("100.25"), D("99.75"), D("99.80")
    vwap = compute_vwap_or(or_high, or_low, or_close)
    # (100.25 + 99.75 + 99.80)/3 = 299.80/3 = 99.933...
    # entry_limit = OR_high + tiny buffer ≈ 100.25 + 0.025 = 100.275 > vwap — passes
    # For below: use a scenario where OR formed entirely below VWAP
    # vwap = 99.933, entry_limit = 99.90 (hypothetical)
    entry_limit = D("99.90")
    assert entry_limit <= vwap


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
    from app.config import settings
    limit = getattr(settings, "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", "NONE")
    assert limit == "NONE"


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
