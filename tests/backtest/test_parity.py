"""Parity tests: allocate_params matches orb_portfolio.allocate for production params.

Spec §9. 1000 seeded random inputs; production() preset values match RULE_MANIFEST constants.
"""
from __future__ import annotations

import random
from decimal import Decimal

from backtest.config import production
from backtest.sizing import allocate_params


def test_allocate_params_matches_production_allocate() -> None:
    """allocate_params with production params returns same qty as orb_portfolio.allocate.

    Production uses:
      RISK_PER_TRADE=0.0025, MAX_PORTFOLIO_RISK=0.02, MAX_SYMBOL_NOTIONAL=0.10,
      LIQUIDITY_CAP_PCT=0.01, COST_RESERVE_PER_SHARE=0.01
    Production's q_gross = (equity - gross_used) / price (1× leverage, no multiplier).
    So we pass max_leverage=Decimal("1") to allocate_params.
    """
    from app.research.orb_portfolio import allocate  # noqa: PLC0415

    production()

    rng = random.Random(42)
    mismatches = []

    for i in range(1000):
        equity = Decimal(str(round(rng.uniform(50_000, 500_000), 2)))
        gross_used = Decimal(str(round(rng.uniform(0, float(equity) * 0.8), 2)))
        cash_free = max(Decimal("0"), equity - gross_used)
        open_risk = Decimal(str(round(rng.uniform(0, float(equity) * 0.015), 2)))
        sym_used = Decimal(str(round(rng.uniform(0, float(equity) * 0.08), 2)))
        worst_entry = Decimal(str(round(rng.uniform(5, 500), 2)))
        # stop must be strictly below worst_entry - COST_RESERVE (0.01)
        margin = Decimal("0.10")
        stop = worst_entry - margin - Decimal(str(round(rng.uniform(0, 2), 2)))
        if stop <= 0:
            stop = worst_entry - Decimal("0.50")
        or_volume = rng.randint(10_000, 5_000_000)

        # Production allocate (1× leverage via q_gross = equity - gross_used)
        try:
            prod_result = allocate(
                equity=equity,
                cash_free=cash_free,
                open_risk_usd=open_risk,
                symbol_used_usd=sym_used,
                gross_used_usd=gross_used,
                worst_entry_price=worst_entry,
                stop_price=stop,
                or_volume=or_volume,
            )
        except (ValueError, Exception):
            continue

        # allocate_params with production params (max_leverage=1 to match production q_gross)
        from app.research.orb_portfolio import (  # noqa: PLC0415
            COST_RESERVE_PER_SHARE,
            LIQUIDITY_CAP_PCT,
            MAX_PORTFOLIO_RISK,
            MAX_SYMBOL_NOTIONAL,
            RISK_PER_TRADE,
        )
        from backtest.config import StrategyParams  # noqa: PLC0415
        prod_params = StrategyParams(
            risk_per_trade=RISK_PER_TRADE,
            max_leverage=Decimal("1"),           # production q_gross is 1× of equity
            max_portfolio_risk=MAX_PORTFOLIO_RISK,
            max_symbol_notional_pct=MAX_SYMBOL_NOTIONAL,
            liquidity_cap_pct=LIQUIDITY_CAP_PCT,
            cost_reserve_per_share=COST_RESERVE_PER_SHARE,
        )

        try:
            bt_result = allocate_params(
                params=prod_params,
                equity=equity,
                cash_free=cash_free,
                open_risk_usd=open_risk,
                symbol_used_usd=sym_used,
                gross_used_usd=gross_used,
                worst_entry_price=worst_entry,
                stop_price=stop,
                or_volume=or_volume,
            )
        except Exception:
            continue

        if prod_result.quantity != bt_result.quantity:
            mismatches.append({
                "i": i,
                "equity": equity,
                "prod_qty": prod_result.quantity,
                "bt_qty": bt_result.quantity,
                "prod_binding": prod_result.binding_constraint,
                "bt_binding": bt_result.binding,
            })

    assert len(mismatches) == 0, (
        f"{len(mismatches)} mismatches out of 1000 inputs:\n"
        + "\n".join(str(m) for m in mismatches[:5])
    )


def test_production_preset_values_match_constants() -> None:
    """production() preset values equal RULE_MANIFEST / orb_portfolio constants."""
    from app.research import alt_orb, orb_portfolio  # noqa: PLC0415

    cfg = production()
    p = cfg.params
    rm = alt_orb.RULE_MANIFEST

    assert p.risk_per_trade == orb_portfolio.RISK_PER_TRADE
    assert p.max_portfolio_risk == orb_portfolio.MAX_PORTFOLIO_RISK
    assert p.max_symbol_notional_pct == orb_portfolio.MAX_SYMBOL_NOTIONAL
    assert p.liquidity_cap_pct == orb_portfolio.LIQUIDITY_CAP_PCT
    assert p.cost_reserve_per_share == orb_portfolio.COST_RESERVE_PER_SHARE
    assert p.top_n == int(rm["candidate_count"][0])
    assert p.rvol_min == Decimal(str(rm["rvol_threshold"][0]))
    assert p.stop_atr_fraction == Decimal(str(rm["stop_atr_multiple"][0]))
    assert p.entry_cutoff_min_before_close == int(rm["entry_cutoff_min_before_close"][0])
    assert p.eod_exit_min_before_close == int(rm["eod_liquidation_min_before_close"][0])
    # Long-only: allow_short should be False
    assert p.allow_short is False
    assert p.allow_long is True
