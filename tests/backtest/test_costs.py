"""Tests for backtest/costs.py."""
from __future__ import annotations

from decimal import Decimal

from backtest.config import CostModel
from backtest.costs import (
    commission,
    entry_commission,
    exit_costs_total,
    sec_fee,
    slippage_dollars,
    taf,
    tick_size,
)

DEFAULT = CostModel()


def test_commission_minimum_fires():
    """When per_share * qty < min_per_order, min_per_order is charged."""
    # 1 share * $0.0035 = $0.0035 < $0.35 minimum
    result = commission(DEFAULT, 1)
    assert result == DEFAULT.commission_min_per_order


def test_commission_scales_with_qty():
    """When qty is large enough, per-share commission exceeds minimum."""
    # 200 shares * $0.0035 = $0.70 > $0.35 min
    result = commission(DEFAULT, 200)
    assert result == Decimal("0.0035") * 200
    assert result > DEFAULT.commission_min_per_order


def test_entry_commission_equals_commission():
    result = entry_commission(DEFAULT, 100)
    assert result == commission(DEFAULT, 100)


def test_sec_fee_on_notional():
    """SEC fee = rate * notional."""
    notional = Decimal("10000")
    result = sec_fee(DEFAULT, notional)
    assert result == DEFAULT.sec_fee_rate * notional


def test_sec_fee_zero_on_zero_notional():
    result = sec_fee(DEFAULT, Decimal("0"))
    assert result == Decimal("0")


def test_taf_caps_at_max():
    """TAF is capped at taf_max_per_trade."""
    # 50001 shares * $0.000166 = $8.30016... > $8.30 max
    result = taf(DEFAULT, 50001)
    assert result == DEFAULT.taf_max_per_trade


def test_taf_below_cap():
    """TAF below cap: per_share * qty."""
    # 100 shares * $0.000166 = $0.0166 < $8.30
    result = taf(DEFAULT, 100)
    assert result == DEFAULT.taf_per_share_sold * 100
    assert result < DEFAULT.taf_max_per_trade


def test_exit_costs_total_includes_all():
    """exit_costs_total = commission + sec_fee + taf."""
    qty = 100
    fill_price = Decimal("50")
    result = exit_costs_total(DEFAULT, qty, fill_price)
    expected = (
        commission(DEFAULT, qty)
        + sec_fee(DEFAULT, fill_price * qty)
        + taf(DEFAULT, qty)
    )
    assert result == expected


def test_slippage_dollars_tick_above_one():
    """For price >= $1, tick size is $0.01."""
    result = slippage_dollars(DEFAULT, 100, Decimal("50.00"), 1)
    # 100 shares * $0.01 * 1 tick = $1.00
    assert result == Decimal("1.00")


def test_slippage_dollars_tick_below_one():
    """For price < $1, tick size is $0.0001."""
    result = slippage_dollars(DEFAULT, 1000, Decimal("0.50"), 1)
    # 1000 * $0.0001 * 1 = $0.10
    assert result == Decimal("0.10")


def test_slippage_zero_ticks():
    result = slippage_dollars(DEFAULT, 100, Decimal("50"), 0)
    assert result == Decimal("0")


def test_tick_size_at_boundary():
    assert tick_size(Decimal("1.00")) == Decimal("0.01")
    assert tick_size(Decimal("0.99")) == Decimal("0.0001")
    assert tick_size(Decimal("100")) == Decimal("0.01")
