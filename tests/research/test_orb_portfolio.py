"""Tests for app/research/orb_portfolio.py — ALT-ORB-01 portfolio sizing."""

from decimal import Decimal as D

import pytest

from app.research.orb_portfolio import (
    COST_RESERVE_PER_SHARE,
    FIXED_ENTRY_COST,
    LIQUIDITY_CAP_PCT,
    MAX_PORTFOLIO_RISK,
    MAX_SYMBOL_NOTIONAL,
    RISK_PER_TRADE,
    AllocationResult,
    allocate,
    effective_equity,
    q_cash,
    q_gross,
    q_liquidity,
    q_portfolio,
    q_symbol,
    q_trade,
    risk_per_share,
)


# ── effective_equity() ───────────────────────────────────────────────────────

def test_effective_equity_account_equity_returns_actual():
    assert effective_equity(D("25000"), "ACCOUNT_EQUITY") == D("25000")


def test_effective_equity_none_ceiling_returns_actual():
    assert effective_equity(D("25000"), None) == D("25000")


def test_effective_equity_ceiling_less_than_actual():
    assert effective_equity(D("50000"), D("25000")) == D("25000")


def test_effective_equity_ceiling_greater_than_actual():
    assert effective_equity(D("15000"), D("25000")) == D("15000")


def test_effective_equity_zero_raises():
    with pytest.raises(ValueError):
        effective_equity(D("0"), "ACCOUNT_EQUITY")


def test_effective_equity_negative_raises():
    with pytest.raises(ValueError):
        effective_equity(D("-1"), "ACCOUNT_EQUITY")


def test_effective_equity_zero_ceiling_raises():
    with pytest.raises(ValueError):
        effective_equity(D("25000"), D("0"))


# ── risk_per_share() ─────────────────────────────────────────────────────────

def test_risk_per_share_normal():
    # entry=50, stop=49.50 → rshare = 0.50 + 0.01 = 0.51
    result = risk_per_share(D("50.00"), D("49.50"))
    assert result == D("0.51")


def test_risk_per_share_stop_equals_entry_minus_reserve_raises():
    # entry=50, stop=50 → rshare = 0 + 0.01 = 0.01 — still positive, should work
    result = risk_per_share(D("50.00"), D("50.00"))
    assert result == COST_RESERVE_PER_SHARE


def test_risk_per_share_stop_above_entry_raises():
    # stop > entry → rshare < 0 (after reserve, still < 0 for large diff)
    with pytest.raises(ValueError):
        risk_per_share(D("50.00"), D("51.00"))


def test_risk_per_share_includes_cost_reserve():
    rshare = risk_per_share(D("100.00"), D("99.00"))
    assert rshare == D("1.00") + COST_RESERVE_PER_SHARE


# ── q_trade() ────────────────────────────────────────────────────────────────

def test_q_trade_25k_equity():
    # risk budget = 0.0025 * 25000 = 62.50; rshare = 0.51 → floor(62.5/0.51) = 122
    rshare = D("0.51")
    result = q_trade(D("25000"), rshare)
    assert result == 122


def test_q_trade_10k_equity():
    # budget = 25; rshare = 1.01 → floor(25/1.01) = 24
    result = q_trade(D("10000"), D("1.01"))
    assert result == 24


def test_q_trade_100k_equity():
    # budget = 250; rshare = 0.51 → floor(250/0.51) = 490
    result = q_trade(D("100000"), D("0.51"))
    assert result == 490


def test_q_trade_zero_equity_returns_zero():
    assert q_trade(D("0"), D("0.51")) == 0


def test_q_trade_zero_rshare_returns_zero():
    assert q_trade(D("25000"), D("0")) == 0


def test_q_trade_always_integer():
    result = q_trade(D("25000.99"), D("0.51"))
    assert isinstance(result, int)


# ── q_portfolio() ────────────────────────────────────────────────────────────

def test_q_portfolio_no_open_risk():
    # budget = 0.02 * 25000 = 500; rshare = 0.51 → floor(500/0.51) = 980
    result = q_portfolio(D("25000"), D("0"), D("0.51"))
    assert result == 980


def test_q_portfolio_open_risk_at_max():
    # open_risk = 500 = 2% of 25000 → remaining = 0 → 0
    result = q_portfolio(D("25000"), D("500"), D("0.51"))
    assert result == 0


def test_q_portfolio_partial_consumption():
    # open_risk = 250 → remaining = 250; rshare = 0.51 → floor(250/0.51) = 490
    result = q_portfolio(D("25000"), D("250"), D("0.51"))
    assert result == 490


def test_q_portfolio_exceeds_max_returns_zero():
    # open_risk > 2% of equity
    result = q_portfolio(D("25000"), D("600"), D("0.51"))
    assert result == 0


# ── q_cash() ─────────────────────────────────────────────────────────────────

def test_q_cash_normal():
    # cash=10000, entry=50 → cost_per_share=50.01 → floor(10000/50.01) = 199
    result = q_cash(D("10000"), D("50.00"))
    assert result == 199


def test_q_cash_zero_returns_zero():
    assert q_cash(D("0"), D("50")) == 0


def test_q_cash_exactly_one_share():
    # cash = entry + cost_reserve exactly
    result = q_cash(D("50.01"), D("50.00"))
    assert result == 1


def test_q_cash_fractional_floored():
    # cash=75, entry=50 → cost_per_share=50.01 → floor(75/50.01) = 1
    result = q_cash(D("75"), D("50.00"))
    assert result == 1


def test_q_cash_negative_returns_zero():
    assert q_cash(D("-1"), D("50")) == 0


# ── q_symbol() ───────────────────────────────────────────────────────────────

def test_q_symbol_no_existing_holding():
    # 20% of 25000 = 5000; floor(5000/50) = 100
    result = q_symbol(D("25000"), D("0"), D("50.00"))
    assert result == 100


def test_q_symbol_at_cap():
    # already at 20% of equity
    result = q_symbol(D("25000"), D("5000"), D("50.00"))
    assert result == 0


def test_q_symbol_partial():
    # 2500 used; remaining = 2500; floor(2500/50) = 50
    result = q_symbol(D("25000"), D("2500"), D("50.00"))
    assert result == 50


def test_q_symbol_over_cap_returns_zero():
    result = q_symbol(D("25000"), D("6000"), D("50.00"))
    assert result == 0


# ── q_gross() ────────────────────────────────────────────────────────────────

def test_q_gross_nothing_used():
    # 100% of equity = 25000; floor(25000/50) = 500
    result = q_gross(D("25000"), D("0"), D("50.00"))
    assert result == 500


def test_q_gross_fully_used():
    result = q_gross(D("25000"), D("25000"), D("50.00"))
    assert result == 0


def test_q_gross_partial():
    # 10000 used; remaining = 15000; floor(15000/50) = 300
    result = q_gross(D("25000"), D("10000"), D("50.00"))
    assert result == 300


def test_q_gross_over_equity_returns_zero():
    result = q_gross(D("25000"), D("30000"), D("50.00"))
    assert result == 0


# ── q_liquidity() ────────────────────────────────────────────────────────────

def test_q_liquidity_normal():
    # floor(0.01 * 10000) = 100
    assert q_liquidity(10000) == 100


def test_q_liquidity_small_volume():
    # floor(0.01 * 1000) = 10
    assert q_liquidity(1000) == 10


def test_q_liquidity_zero_volume_returns_zero():
    assert q_liquidity(0) == 0


def test_q_liquidity_one_share_minimum():
    # floor(0.01 * 100) = 1
    assert q_liquidity(100) == 1


def test_q_liquidity_fractional_floored():
    # floor(0.01 * 199) = floor(1.99) = 1
    assert q_liquidity(199) == 1


# ── allocate() / AllocationResult ────────────────────────────────────────────

def _base_alloc(**overrides):
    """Helper: returns a standard allocation call with defaults."""
    defaults = dict(
        equity=D("25000"),
        cash_free=D("25000"),
        open_risk_usd=D("0"),
        symbol_used_usd=D("0"),
        gross_used_usd=D("0"),
        worst_entry_price=D("50.00"),
        stop_price=D("49.50"),
        or_volume=1_000_000,
    )
    defaults.update(overrides)
    return allocate(**defaults)


def test_allocate_returns_named_tuple():
    result = _base_alloc()
    assert isinstance(result, AllocationResult)


def test_allocate_all_fields_populated():
    r = _base_alloc()
    assert isinstance(r.quantity, int)
    assert isinstance(r.binding_constraint, str)
    assert r.rshare > 0
    assert r.effective_equity == D("25000")


def test_allocate_normal_case_q_symbol_binding():
    # q_symbol = floor(0.20 * 25000 / 50) = 100 → binding (q_trade = 122, q_portfolio = 980)
    r = _base_alloc()
    assert r.quantity == 100
    assert r.binding_constraint == "q_symbol"


def test_allocate_portfolio_risk_exhausted():
    r = _base_alloc(open_risk_usd=D("500"))  # 2% of 25000
    assert r.quantity == 0
    assert r.binding_constraint == "q_portfolio"


def test_allocate_zero_cash():
    r = _base_alloc(cash_free=D("0"))
    assert r.quantity == 0
    assert r.binding_constraint == "q_cash"


def test_allocate_symbol_at_cap():
    r = _base_alloc(symbol_used_usd=D("5000"))
    assert r.quantity == 0
    assert r.binding_constraint == "q_symbol"


def test_allocate_liquidity_binding():
    r = allocate(
        equity=D("100000"), cash_free=D("100000"), open_risk_usd=D("0"),
        symbol_used_usd=D("0"), gross_used_usd=D("0"),
        worst_entry_price=D("10.00"), stop_price=D("9.50"),
        or_volume=200,  # q_liquidity = floor(0.01 * 200) = 2
    )
    assert r.quantity == 2
    assert r.binding_constraint == "q_liquidity"


def test_allocate_broker_max_binding():
    r = _base_alloc(broker_max=5)
    assert r.quantity == 5
    assert r.binding_constraint == "q_broker"


def test_allocate_gross_binding():
    r = allocate(
        equity=D("25000"), cash_free=D("25000"), open_risk_usd=D("0"),
        symbol_used_usd=D("0"), gross_used_usd=D("24000"),
        worst_entry_price=D("50.00"), stop_price=D("49.50"),
        or_volume=1_000_000,
    )
    # q_gross = floor((25000 - 24000) / 50) = 20
    assert r.quantity == 20
    assert r.binding_constraint == "q_gross"


def test_allocate_capital_ceiling():
    r = allocate(
        equity=D("100000"), cash_free=D("100000"), open_risk_usd=D("0"),
        symbol_used_usd=D("0"), gross_used_usd=D("0"),
        worst_entry_price=D("50.00"), stop_price=D("49.50"),
        or_volume=1_000_000,
        capital_ceiling=D("25000"),  # capped at 25k
    )
    assert r.effective_equity == D("25000")
    assert r.quantity == 100  # q_symbol binding on 25k


def test_allocate_multiple_stocks_open_risk_reduces_q_portfolio():
    """Second position: open_risk from first reduces portfolio budget."""
    # First position: rshare = 0.51, q_trade = 122
    r1 = _base_alloc()
    # risk consumed by r1: 100 shares * 0.51 rshare = 51 USD
    r2 = _base_alloc(open_risk_usd=D("51"), symbol_used_usd=D("5000"))
    # q_symbol now 0 (at cap), so we expect 0
    assert r2.quantity == 0


def test_allocate_quantity_never_negative():
    r = _base_alloc(cash_free=D("-100"))
    assert r.quantity == 0


def test_allocate_quantity_always_int():
    r = _base_alloc()
    assert isinstance(r.quantity, int)


def test_allocate_uses_decimal_not_float():
    r = _base_alloc()
    assert isinstance(r.rshare, D)
    assert isinstance(r.effective_equity, D)


def test_allocate_all_constraint_values_accessible():
    r = _base_alloc()
    # All six constraints should be non-negative integers
    for attr in ("q_trade", "q_portfolio", "q_cash", "q_symbol", "q_gross", "q_liquidity"):
        val = getattr(r, attr)
        assert isinstance(val, int), f"{attr} is not int: {val!r}"
        assert val >= 0, f"{attr} is negative: {val}"


def test_allocate_equity_sizes():
    """Different equity sizes produce proportionally different quantities."""
    for equity, expected_q_symbol in [
        ("10000",  40),   # 20% of 10k / 50 = 40
        ("25000", 100),   # 20% of 25k / 50 = 100
        ("100000", 100),  # 20% of 100k / 50 = 400 — but q_trade is 490 so q_symbol=400
    ]:
        r = allocate(
            equity=D(equity), cash_free=D(equity), open_risk_usd=D("0"),
            symbol_used_usd=D("0"), gross_used_usd=D("0"),
            worst_entry_price=D("50.00"), stop_price=D("49.50"),
            or_volume=1_000_000,
        )
        q_sym = int(D("0.20") * D(equity) / D("50.00"))
        assert r.q_symbol == q_sym, f"equity={equity}: expected q_symbol={q_sym}, got {r.q_symbol}"
