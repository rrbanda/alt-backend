"""Commission, regulatory fees, and slippage costs.

Spec §6. All amounts are Decimal. Charged at fill time.

Known optimisms (stated in every report):
- Limit-order fills assume no queue position and no adverse selection.
- Stop fills assume liquidity at the bar open on gaps.
- No borrow cost or availability check for shorts.
- No halts/LULD modelling.
"""

from __future__ import annotations

from decimal import Decimal

from backtest.config import CostModel


def tick_size(price: Decimal) -> Decimal:
    """$0.01 for prices >= $1, $0.0001 below (Alpaca US equity tick convention)."""
    return Decimal("0.01") if price >= Decimal("1") else Decimal("0.0001")


def commission(model: CostModel, qty: int) -> Decimal:
    """Per-order commission: max(min_per_order, per_share * qty)."""
    per_share = model.commission_per_share * Decimal(qty)
    return max(model.commission_min_per_order, per_share)


def entry_commission(model: CostModel, qty: int) -> Decimal:
    """Commission on entry order."""
    return commission(model, qty)


def sec_fee(model: CostModel, notional: Decimal) -> Decimal:
    """SEC fee on sell notional. Only charged on sells/short-entries."""
    return model.sec_fee_rate * notional


def taf(model: CostModel, qty: int) -> Decimal:
    """FINRA TAF on sells: min(per_share * qty, max_per_trade)."""
    raw = model.taf_per_share_sold * Decimal(qty)
    return min(raw, model.taf_max_per_trade)


def exit_costs_total(model: CostModel, qty: int, fill_price: Decimal) -> Decimal:
    """Total exit costs: commission + SEC fee + TAF (all apply on exit/sell).

    For shorts the entry is a sell; apply sell fees there and commission-only on exit.
    This function is for the typical long-exit (sell) or short-entry (sell) case.
    """
    notional = fill_price * Decimal(qty)
    return commission(model, qty) + sec_fee(model, notional) + taf(model, qty)


def slippage_dollars(
    model: CostModel, qty: int, price: Decimal, n_ticks: int
) -> Decimal:
    """Slippage cost in dollars: tick_size(price) * qty * n_ticks + bps component."""
    tick = tick_size(price)
    base = tick * Decimal(qty) * Decimal(n_ticks)
    if model.slippage_bps_extra > 0:
        bps = model.slippage_bps_extra * Decimal("0.0001") * price * Decimal(qty)
        return base + bps
    return base


def entry_slippage_price(
    model: CostModel, fill_price: Decimal, side: str
) -> Decimal:
    """Adjust fill price for entry slippage (increases cost).

    Long: price moves up by slippage_ticks_entry ticks.
    Short: price moves down (worse for short entries).
    """
    tick = tick_size(fill_price)
    adj = tick * Decimal(model.slippage_ticks_entry)
    if side == "long":
        return fill_price + adj
    return fill_price - adj


def exit_slippage_price(
    model: CostModel, fill_price: Decimal, side: str
) -> Decimal:
    """Adjust fill price for exit slippage (decreases proceeds).

    Long exit (sell): price moves down.
    Short exit (buy): price moves up.
    """
    tick = tick_size(fill_price)
    adj = tick * Decimal(model.slippage_ticks_exit)
    if side == "long":
        return fill_price - adj
    return fill_price + adj
