"""Tests for ORB improvement changes: stop_at_or_low, is_range_valid, RULE_MANIFEST
parameters, 2R target price math, and updated portfolio sizing."""

from decimal import Decimal as D

import pytest

from app.research.alt_orb import (
    RULE_MANIFEST,
    is_range_valid,
    stop_at_or_low,
    tick_round_down,
)
from app.research.orb_portfolio import MAX_SYMBOL_NOTIONAL, allocate, q_symbol


# ── RULE_MANIFEST changes ────────────────────────────────────────────────────

def test_rvol_threshold_is_1_0():
    # Restored to paper's 1.0 (Zarattini 2024). Strategy uses rank-based top-20;
    # 1.0 is a floor, not a gate. 1.5 on IEX (~5% of tape) = ~30× real RVOL.
    assert RULE_MANIFEST["rvol_threshold"][0] == D("1.0")


def test_entry_ttl_is_60():
    assert RULE_MANIFEST["entry_ttl_seconds"][0] == 60


def test_candle_confirm_seconds_is_60():
    assert RULE_MANIFEST["candle_confirm_seconds"][0] == 60


def test_profit_target_r_is_2():
    assert RULE_MANIFEST["profit_target_r"][0] == D("2.0")


def test_premarket_gap_min_pct_is_2_percent():
    assert RULE_MANIFEST["premarket_gap_min_pct"][0] == D("0.02")


def test_or_range_min_pct():
    assert RULE_MANIFEST["or_range_min_pct"][0] == D("0.001")


def test_or_range_max_atr_multiple():
    # ATR-multiple replaces price-% max: 3×ATR14 allows catalyst gaps while blocking gap-and-traps
    assert RULE_MANIFEST["or_range_max_atr_multiple"][0] == D("3.0")


def test_spy_sma_period():
    assert RULE_MANIFEST["spy_sma_period"][0] == 200


# ── stop_at_or_low() ─────────────────────────────────────────────────────────

def test_stop_at_or_low_basic():
    result = stop_at_or_low(D("49.75"))
    assert result == D("49.75")


def test_stop_at_or_low_tick_rounded():
    # 49.754 → rounds down to 49.75
    result = stop_at_or_low(D("49.754"))
    assert result == D("49.75")


def test_stop_at_or_low_zero_raises():
    with pytest.raises(ValueError):
        stop_at_or_low(D("0"))


def test_stop_at_or_low_negative_raises():
    with pytest.raises(ValueError):
        stop_at_or_low(D("-1"))


def test_stop_at_or_low_requires_decimal():
    with pytest.raises(TypeError):
        stop_at_or_low(49.75)  # type: ignore[arg-type]


def test_stop_at_or_low_wider_than_atr_stop():
    """OR-low stop must be wider than 0.10×ATR stop for typical setups."""
    or_low  = D("99.50")
    entry   = D("100.25")
    atr     = D("2.00")
    old_stop = entry - D("0.10") * atr    # = 100.05 — distance 0.20
    new_stop = stop_at_or_low(or_low)     # = 99.50 — distance 0.75
    assert new_stop < old_stop            # new stop is further from entry (wider protection)


def test_stop_at_or_low_penny_stock_tick():
    # Price below $1 uses $0.0001 tick
    result = stop_at_or_low(D("0.9876"))
    assert result == D("0.9876")


# ── is_range_valid() ─────────────────────────────────────────────────────────

def test_is_range_valid_normal():
    # 0.5% range: 50.25 high, 50.00 low → range = 0.25/50 = 0.5% — valid
    ok, reason = is_range_valid(D("50.25"), D("50.00"))
    assert ok is True
    assert reason == "VALID"


def test_is_range_valid_too_narrow():
    # 0.05% range: 50.025 high, 50.00 low → range = 0.025/50 = 0.05% < 0.1%
    ok, reason = is_range_valid(D("50.025"), D("50.00"))
    assert ok is False
    assert reason == "RANGE_TOO_NARROW"


def test_is_range_valid_too_wide():
    # Range = 10.00, ATR = 2.00 → 10.00 > 3×2.00 = 6.00 → RANGE_TOO_WIDE
    ok, reason = is_range_valid(D("60.00"), D("50.00"), atr=D("2.00"))
    assert ok is False
    assert reason == "RANGE_TOO_WIDE"


def test_is_range_valid_too_wide_no_atr():
    # Without ATR, the max check is skipped — range passes (ATR is required for max gate)
    ok, reason = is_range_valid(D("60.00"), D("50.00"))
    assert ok is True
    assert reason == "VALID"


def test_is_range_valid_exactly_at_max():
    # Range = 6.00 = exactly 3×ATR(2.00) — valid (not strictly greater)
    ok, reason = is_range_valid(D("56.00"), D("50.00"), atr=D("2.00"))
    assert ok is True
    assert reason == "VALID"


def test_is_range_valid_catalyst_stock_10pct_or():
    # FDA approval: 10% OR on $50 stock, ATR=$2 → range=$5 = 2.5×ATR < 3×ATR → valid
    ok, reason = is_range_valid(D("55.00"), D("50.00"), atr=D("2.00"))
    assert ok is True
    assert reason == "VALID"


def test_is_range_valid_exactly_at_min():
    # Exactly 0.1%: 50.05 high, 50.00 low → range = 0.05/50 = 0.1% — valid
    ok, reason = is_range_valid(D("50.05"), D("50.00"))
    assert ok is True
    assert reason == "VALID"


def test_is_range_valid_high_equals_low():
    ok, reason = is_range_valid(D("50.00"), D("50.00"))
    assert ok is False
    assert reason == "INVALID_OR_BOUNDARIES"


def test_is_range_valid_high_below_low():
    ok, reason = is_range_valid(D("49.00"), D("50.00"))
    assert ok is False
    assert reason == "INVALID_OR_BOUNDARIES"


def test_is_range_valid_zero_low():
    ok, reason = is_range_valid(D("1.00"), D("0"))
    assert ok is False
    assert reason == "INVALID_OR_BOUNDARIES"


def test_is_range_valid_negative_low():
    ok, reason = is_range_valid(D("1.00"), D("-1"))
    assert ok is False
    assert reason == "INVALID_OR_BOUNDARIES"


# ── 2R target price math ─────────────────────────────────────────────────────

def test_2r_target_price():
    avg_entry = D("50.25")
    stop      = D("49.50")
    risk      = avg_entry - stop             # 0.75
    target_r  = RULE_MANIFEST["profit_target_r"][0]  # 2.0
    target    = avg_entry + target_r * risk  # 50.25 + 2*0.75 = 51.75
    assert target == D("51.75")


def test_2r_target_always_above_entry():
    for entry_s, stop_s in [("100.00", "99.00"), ("50.25", "49.75"), ("20.05", "20.00")]:
        e, s = D(entry_s), D(stop_s)
        t = e + D("2.0") * (e - s)
        assert t > e, f"target {t} not above entry {e}"


def test_2r_target_tick_rounded():
    # entry=50.00, stop=49.50 → risk=0.50 → raw target=51.00 → tick=51.00
    entry = D("50.00")
    stop  = D("49.50")
    risk  = entry - stop
    raw   = entry + D("2.0") * risk
    result = tick_round_down(raw)
    assert result == D("51.00")


# ── MAX_SYMBOL_NOTIONAL is 10% ────────────────────────────────────────────────

def test_max_symbol_notional_is_10_pct():
    assert MAX_SYMBOL_NOTIONAL == D("0.10")


def test_q_symbol_uses_10_pct():
    # 10% of 25000 = 2500; floor(2500/50) = 50
    result = q_symbol(D("25000"), D("0"), D("50.00"))
    assert result == 50


def test_q_symbol_cap_at_2500_on_25k():
    # At 10% cap: symbol_used = 2500 → 0 remaining
    result = q_symbol(D("25000"), D("2500"), D("50.00"))
    assert result == 0


def test_allocate_binding_at_10_pct():
    r = allocate(
        equity=D("25000"), cash_free=D("25000"), open_risk_usd=D("0"),
        symbol_used_usd=D("0"), gross_used_usd=D("0"),
        worst_entry_price=D("50.00"), stop_price=D("49.50"),
        or_volume=1_000_000,
    )
    assert r.quantity == 50
    assert r.binding_constraint == "q_symbol"


def test_allocate_10k_equity_q_symbol():
    # 10% of 10k / $50 = 20 shares
    r = allocate(
        equity=D("10000"), cash_free=D("10000"), open_risk_usd=D("0"),
        symbol_used_usd=D("0"), gross_used_usd=D("0"),
        worst_entry_price=D("50.00"), stop_price=D("49.50"),
        or_volume=1_000_000,
    )
    assert r.q_symbol == 20


# ── Integration: stop_at_or_low feeds allocate correctly ─────────────────────

def test_wider_stop_reduces_position_size():
    """With OR-low stop (wider), risk/share is larger, so q_trade is smaller."""
    entry       = D("100.25")
    old_stop    = entry - D("0.10") * D("2.00")  # 0.10×ATR → 100.05 → risk 0.21/share
    new_stop    = D("99.50")                       # OR low → risk 0.76/share

    r_old = allocate(
        equity=D("25000"), cash_free=D("25000"), open_risk_usd=D("0"),
        symbol_used_usd=D("0"), gross_used_usd=D("0"),
        worst_entry_price=entry, stop_price=old_stop,
        or_volume=1_000_000,
    )
    r_new = allocate(
        equity=D("25000"), cash_free=D("25000"), open_risk_usd=D("0"),
        symbol_used_usd=D("0"), gross_used_usd=D("0"),
        worst_entry_price=entry, stop_price=new_stop,
        or_volume=1_000_000,
    )
    # Wider stop → larger rshare → smaller q_trade (position auto-sized for same dollar risk)
    assert r_new.q_trade < r_old.q_trade
    assert r_new.rshare > r_old.rshare
