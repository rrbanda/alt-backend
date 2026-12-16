"""Tests for backtest/config.py — hash stability and production() parity."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from backtest.config import CostModel, RunConfig, StrategyParams, config_hash, paper, production


def test_config_hash_stability() -> None:
    """Same config must always produce the same hash."""
    cfg = paper()
    assert config_hash(cfg) == config_hash(cfg)


def test_config_hash_changes_on_param_change() -> None:
    """Different config must produce different hash."""
    cfg1 = paper()
    cfg2 = paper(name="other")
    assert config_hash(cfg1) != config_hash(cfg2)


def test_config_hash_is_hex_64() -> None:
    assert len(config_hash(paper())) == 64
    assert all(c in "0123456789abcdef" for c in config_hash(paper()))


def test_strategy_params_defaults_are_paper_values() -> None:
    p = StrategyParams()
    assert p.risk_per_trade == Decimal("0.01")
    assert p.max_leverage == Decimal("4")
    assert p.stop_atr_fraction == Decimal("0.10")
    assert p.rvol_min == Decimal("1.0")
    assert p.top_n == 20
    assert p.allow_short is True      # paper trades both directions
    assert p.entry_mode == "stop_at_or"
    assert p.profit_target_r is None  # paper has no profit target
    assert p.eod_exit_min_before_close == 0  # paper exits at close


def test_production_risk_per_trade_matches_orb_portfolio() -> None:
    from app.research import orb_portfolio

    prod = production()
    assert prod.params.risk_per_trade == orb_portfolio.RISK_PER_TRADE


def test_production_max_portfolio_risk_matches_orb_portfolio() -> None:
    from app.research import orb_portfolio

    prod = production()
    assert prod.params.max_portfolio_risk == orb_portfolio.MAX_PORTFOLIO_RISK


def test_production_liquidity_cap_matches_orb_portfolio() -> None:
    from app.research import orb_portfolio

    prod = production()
    assert prod.params.liquidity_cap_pct == orb_portfolio.LIQUIDITY_CAP_PCT


def test_production_cost_reserve_matches_orb_portfolio() -> None:
    from app.research import orb_portfolio

    prod = production()
    assert prod.params.cost_reserve_per_share == orb_portfolio.COST_RESERVE_PER_SHARE


def test_production_top_n_matches_rule_manifest() -> None:
    from app.research.alt_orb import RULE_MANIFEST

    prod = production()
    assert prod.params.top_n == int(RULE_MANIFEST["candidate_count"][0])


def test_production_rvol_min_matches_rule_manifest() -> None:
    from app.research.alt_orb import RULE_MANIFEST

    prod = production()
    assert prod.params.rvol_min == Decimal(str(RULE_MANIFEST["rvol_threshold"][0]))


def test_production_stop_atr_fraction_matches_rule_manifest() -> None:
    from app.research.alt_orb import RULE_MANIFEST

    prod = production()
    assert prod.params.stop_atr_fraction == Decimal(str(RULE_MANIFEST["stop_atr_multiple"][0]))


def test_production_entry_cutoff_matches_rule_manifest() -> None:
    from app.research.alt_orb import RULE_MANIFEST

    prod = production()
    assert prod.params.entry_cutoff_min_before_close == int(
        RULE_MANIFEST["entry_cutoff_min_before_close"][0]
    )


def test_production_eod_exit_matches_rule_manifest() -> None:
    from app.research.alt_orb import RULE_MANIFEST

    prod = production()
    assert prod.params.eod_exit_min_before_close == int(
        RULE_MANIFEST["eod_liquidation_min_before_close"][0]
    )


def test_production_allow_short_matches_direction() -> None:
    from app.research.alt_orb import RULE_MANIFEST

    prod = production()
    # Production is long-only per RULE_MANIFEST direction = "long_only"
    expected_short = RULE_MANIFEST["direction"][0] != "long_only"
    assert prod.params.allow_short == expected_short


def test_runconfig_is_frozen() -> None:
    cfg = paper()
    with pytest.raises((AttributeError, TypeError)):
        cfg.name = "mutated"  # type: ignore[misc]


def test_strategy_params_is_frozen() -> None:
    p = StrategyParams()
    with pytest.raises((AttributeError, TypeError)):
        p.top_n = 999  # type: ignore[misc]


def test_paper_and_production_have_different_hashes() -> None:
    assert config_hash(paper()) != config_hash(production())


def test_paper_defaults_no_regime_filters() -> None:
    p = StrategyParams()
    assert p.macro_blackout is False
    assert p.bear_regime_reduction is False
    assert p.min_quantity == 1


def test_production_enables_regime_filters() -> None:
    prod = production()
    assert prod.params.macro_blackout is True
    assert prod.params.bear_regime_reduction is True
    assert prod.params.min_quantity == 5


def test_decimal_fields_round_trip_through_json() -> None:
    """config_hash must not raise for Decimal fields."""
    cfg = RunConfig(
        name="test",
        start=date(2016, 1, 4),
        end=date(2023, 2, 28),
        initial_equity=Decimal("123456.789"),
        params=StrategyParams(risk_per_trade=Decimal("0.0025")),
        costs=CostModel(commission_per_share=Decimal("0.0035")),
    )
    h = config_hash(cfg)
    assert len(h) == 64
