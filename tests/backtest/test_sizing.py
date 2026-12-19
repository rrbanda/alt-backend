"""Tests for backtest/sizing.py."""
from __future__ import annotations

from decimal import Decimal

from backtest.config import StrategyParams
from backtest.sizing import SizingResult, allocate_params

# Base params for paper-mode (no optional constraints active)
_PAPER = StrategyParams(
    risk_per_trade=Decimal("0.01"),   # 1% per trade
    max_leverage=Decimal("4"),
    max_portfolio_risk=None,
    max_symbol_notional_pct=None,
    liquidity_cap_pct=None,
    cost_reserve_per_share=Decimal("0"),
)


def _call(
    params: StrategyParams = _PAPER,
    equity: str = "100000",
    cash_free: str = "100000",
    open_risk: str = "0",
    sym_used: str = "0",
    gross_used: str = "0",
    worst_entry: str = "50",
    stop: str = "49",    # rshare = 50-49 = 1 (with reserve=0)
    or_volume: int = 100000,
) -> SizingResult:
    return allocate_params(
        params=params,
        equity=Decimal(equity),
        cash_free=Decimal(cash_free),
        open_risk_usd=Decimal(open_risk),
        symbol_used_usd=Decimal(sym_used),
        gross_used_usd=Decimal(gross_used),
        worst_entry_price=Decimal(worst_entry),
        stop_price=Decimal(stop),
        or_volume=or_volume,
    )


def test_q_trade_binds():
    """q_trade binds when equity is small relative to risk."""
    # equity=1000, risk=1%, rshare=$1 → q_trade=10
    # q_gross = 4*1000 / 50 = 80, so q_trade=10 binds
    r = _call(equity="1000", cash_free="1000")
    assert r.quantity == 10
    assert r.binding == "q_trade"


def test_q_gross_binds():
    """q_gross binds when equity is used up."""
    # max_leverage=1 (no leverage), gross_used = 90000 of 100k equity
    # q_gross = (1*100000 - 90000) / 50 = 200
    # q_trade = 1% * 100000 / 1 = 1000 → q_gross binds
    params = StrategyParams(
        risk_per_trade=Decimal("0.01"),
        max_leverage=Decimal("1"),
        max_portfolio_risk=None,
        max_symbol_notional_pct=None,
        liquidity_cap_pct=None,
        cost_reserve_per_share=Decimal("0"),
    )
    r = _call(params=params, gross_used="90000")
    assert r.quantity == 200
    assert "q_gross" in r.binding


def test_q_portfolio_binds():
    """q_portfolio binds when open_risk is near max_portfolio_risk limit."""
    # max_portfolio_risk=0.02 → budget = 0.02 * 100000 = 2000
    # open_risk=1900 → remaining = 100 → q_portfolio = 100/1 = 100
    # q_trade = 1000 → q_portfolio binds
    params = StrategyParams(
        risk_per_trade=Decimal("0.01"),
        max_leverage=Decimal("4"),
        max_portfolio_risk=Decimal("0.02"),
        max_symbol_notional_pct=None,
        liquidity_cap_pct=None,
        cost_reserve_per_share=Decimal("0"),
    )
    r = _call(params=params, open_risk="1900")
    assert r.quantity == 100
    assert r.binding == "q_portfolio"


def test_q_symbol_binds():
    """q_symbol binds when symbol notional cap is nearly exhausted."""
    # max_symbol_notional_pct=0.10 → cap = 10000 of 100k
    # sym_used=9500 → remaining = 500 → q_symbol = 500/50 = 10
    # q_trade = 1000 → q_symbol binds
    params = StrategyParams(
        risk_per_trade=Decimal("0.01"),
        max_leverage=Decimal("4"),
        max_portfolio_risk=None,
        max_symbol_notional_pct=Decimal("0.10"),
        liquidity_cap_pct=None,
        cost_reserve_per_share=Decimal("0"),
    )
    r = _call(params=params, sym_used="9500")
    assert r.quantity == 10
    assert r.binding == "q_symbol"


def test_q_liquidity_binds():
    """q_liquidity binds when OR volume is small."""
    # liquidity_cap_pct=0.01 → cap = 0.01 * 500 = 5 shares
    # q_trade = 1000 → q_liquidity binds
    params = StrategyParams(
        risk_per_trade=Decimal("0.01"),
        max_leverage=Decimal("4"),
        max_portfolio_risk=None,
        max_symbol_notional_pct=None,
        liquidity_cap_pct=Decimal("0.01"),
        cost_reserve_per_share=Decimal("0"),
    )
    r = _call(params=params, or_volume=500)
    assert r.quantity == 5
    assert r.binding == "q_liquidity"


def test_q_cash_only_when_max_leverage_one():
    """q_cash constraint is only active when max_leverage == 1."""
    params_no_lev = StrategyParams(
        risk_per_trade=Decimal("0.01"),
        max_leverage=Decimal("1"),
        max_portfolio_risk=None,
        max_symbol_notional_pct=None,
        liquidity_cap_pct=None,
        cost_reserve_per_share=Decimal("0"),
    )
    # cash_free=5000, worst_entry=50, reserve=0 → q_cash = 5000/50 = 100
    # q_trade = 1000, q_gross = (1*100000 - 0)/50 = 2000 → q_cash binds
    r = _call(params=params_no_lev, cash_free="5000")
    assert r.quantity == 100
    assert r.binding == "q_cash"

    # With max_leverage=4, q_cash is inactive
    params_lev = StrategyParams(
        risk_per_trade=Decimal("0.01"),
        max_leverage=Decimal("4"),
        max_portfolio_risk=None,
        max_symbol_notional_pct=None,
        liquidity_cap_pct=None,
        cost_reserve_per_share=Decimal("0"),
    )
    r2 = _call(params=params_lev, cash_free="5000")
    assert r2.binding != "q_cash"


def test_zero_quantity_when_rshare_nonpositive():
    """rshare <= 0 (stop >= entry) returns quantity 0."""
    r = _call(worst_entry="50", stop="50")  # rshare = 0
    assert r.quantity == 0


def test_zero_quantity_when_stop_above_entry():
    r = _call(worst_entry="50", stop="51")  # stop > entry → rshare < 0
    assert r.quantity == 0


def test_cost_reserve_increases_rshare():
    """cost_reserve_per_share > 0 increases rshare and reduces qty."""
    p_no_reserve = _PAPER
    p_with_reserve = StrategyParams(
        risk_per_trade=Decimal("0.01"),
        max_leverage=Decimal("4"),
        max_portfolio_risk=None,
        max_symbol_notional_pct=None,
        liquidity_cap_pct=None,
        cost_reserve_per_share=Decimal("0.50"),
    )
    r_no = _call(params=p_no_reserve)
    r_with = _call(params=p_with_reserve)
    # With reserve, rshare is larger, so qty is smaller
    assert r_with.rshare > r_no.rshare
    assert r_with.quantity < r_no.quantity



def test_short_sizes_on_distance_to_stop_above_entry():
    """A short's stop sits above its entry; it must size, not be refused."""
    r = allocate_params(
        params=_PAPER, equity=Decimal("100000"), cash_free=Decimal("100000"),
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=Decimal("49"), stop_price=Decimal("50"), or_volume=100000,
        side="short",
    )
    assert r.quantity > 0 and r.rshare == Decimal("1")


def test_short_with_stop_below_entry_sizes_to_zero():
    r = allocate_params(
        params=_PAPER, equity=Decimal("100000"), cash_free=Decimal("100000"),
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=Decimal("50"), stop_price=Decimal("49"), or_volume=100000,
        side="short",
    )
    assert r.quantity == 0
