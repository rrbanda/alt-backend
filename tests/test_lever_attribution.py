"""Per-lever counterfactual attribution (AI lever registry, phase 1a).

Attribution only: compute_entry_size's quantity, planned_risk, rejection and the
existing counterfactual fields must be identical to the pre-attribution code
(_reference_compute_entry_size is a verbatim copy of it), and lever_effects must
describe each lever correctly in every mode. Synthetic symbols and amounts only.
"""

from __future__ import annotations

import itertools
import json
import os
import uuid
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.execution.intents import AccountState, ORBSessionState
from app.orb_entry import (
    _DETERMINISTIC_HAIRCUT_FACTOR,
    _DOUBTFUL_FACTOR,
    _MIN_QUANTITY,
    _PRED_RETURN_MAX_SCALE,
    _PRED_RETURN_MIN_SCALE,
    _PRED_RETURN_PIVOT,
    _REGIME_HAIRCUT_FLOOR,
    _SPY_BELOW_SMA200_FACTOR,
    _VIX_STRESS_FACTOR,
    EntrySizing,
    _as_factor,
    _floor_scaled,
    compute_entry_size,
    logger,
)
from app.orb_utilities import AGI_LEVERS

# ── Reference: compute_entry_size exactly as it was before lever attribution ──
# Verbatim copy from origin/main 2e41dad (renamed). Do not edit.


def _reference_compute_entry_size(
    *,
    base_qty: int,
    base_planned_risk: Decimal,
    risk_budget: Decimal | None,
    gate_active: bool,
    intel_tier: str,
    spy_below_sma200: bool,
    vix_stress: bool,
    agi_direction_multiplier: float,
    agi_tail_multiplier: float,
    predicted_return_pct: float | None,
    intel_model_tier: str,
    open_positions: int,
    max_open_positions: int,
    doubtful_sizing_enabled: bool = False,
    min_quantity: int = _MIN_QUANTITY,
) -> EntrySizing:
    """Apply all post-allocation size modifiers. Pure function — no I/O.

    Order and semantics:
      1. Intelligence tier (active_paper only): doubtful → 50%, but ONLY when
         doubtful_sizing_enabled; otherwise the 50% quantity is recorded as a
         counterfactual and the baseline is traded.
      2. One regime haircut = max(0.5, min(SPY<SMA200 0.5, VIX stress 0.5,
         alt-agi direction factor, alt-agi tail factor)). alt-agi factors apply
         only in active_paper.
      3. predicted_return_pct: LOG-ONLY counterfactual. Never applied.
      4. Deterministic-model haircut (active_paper only): 85% when the session
         already holds >= 60% of max open positions.
      5. Invariant: quantity <= base_qty and planned_risk <= base_planned_risk
         and planned_risk <= risk_budget. Clamped (and logged) if ever violated.

    planned_risk is recomputed as (base_planned_risk / base_qty) * quantity, i.e.
    exact per-share risk × final shares.
    """
    if base_qty <= 0:
        return EntrySizing(0, Decimal("0"), f"BELOW_MIN_QUANTITY_FINAL:{max(base_qty, 0)}")

    qty = base_qty

    # 1. Intelligence tier. The doubtful 50% reduction is LOG-ONLY unless
    #    doubtful_sizing_enabled (ALT_AGI_DOUBTFUL_SIZING_ENABLED, default False).
    doubtful_cf: int | None = None
    if gate_active and intel_tier == "doubtful":
        doubtful_cf = _floor_scaled(qty, _DOUBTFUL_FACTOR)
        if doubtful_sizing_enabled:
            qty = doubtful_cf
            if qty < min_quantity:
                return EntrySizing(
                    qty, Decimal("0"), f"BELOW_MIN_QUANTITY_AFTER_INTEL:{qty}",
                    doubtful_counterfactual_qty=doubtful_cf,
                )

    # 2. ONE regime haircut. SPY<SMA200, alt-agi direction (largely SPY vs
    #    SMA50/SMA200 — the same trend signal), VIX stress and alt-agi
    #    elevated_tail_risk (same implied-vol family) are correlated views of one
    #    market state. They are combined with min(), never multiplied, and the
    #    result is floored at 0.5 so stacking can never reach 1/16.
    spy_f = _SPY_BELOW_SMA200_FACTOR if spy_below_sma200 else Decimal("1")
    vix_f = _VIX_STRESS_FACTOR if vix_stress else Decimal("1")
    agi_dir_f = _as_factor(agi_direction_multiplier) if gate_active else Decimal("1")
    agi_tail_f = _as_factor(agi_tail_multiplier) if gate_active else Decimal("1")
    raw_regime_f = min(spy_f, vix_f, agi_dir_f, agi_tail_f)
    regime_f = max(_REGIME_HAIRCUT_FLOOR, raw_regime_f)
    if regime_f < 1:
        qty = _floor_scaled(qty, regime_f)
        if qty < min_quantity:
            if spy_below_sma200 and spy_f == raw_regime_f:
                reason = "BEAR_REGIME"
            elif vix_stress and vix_f == raw_regime_f:
                reason = "VIX_STRESS"
            else:
                reason = "REGIME"
            return EntrySizing(
                qty, Decimal("0"), f"BELOW_MIN_QUANTITY_{reason}:{qty}",
                regime_factor=regime_f, doubtful_counterfactual_qty=doubtful_cf,
            )

    # 3. predicted_return_pct — counterfactual only. alt-agi's value is
    #    ATR/or_open x regime x catalyst multipliers: a volatility measure, not a
    #    validated return forecast, and it already embeds the regime applied above.
    cf_qty: int | None = None
    if gate_active and intel_tier == "approved" and predicted_return_pct is not None:
        try:
            pred = Decimal(str(predicted_return_pct))
            if pred.is_finite():
                scale = min(_PRED_RETURN_MAX_SCALE, max(_PRED_RETURN_MIN_SCALE, pred / _PRED_RETURN_PIVOT))
                cf_qty = _floor_scaled(qty, scale)
        except Exception:
            cf_qty = None

    # 4. Deterministic-model haircut when heavily deployed
    if (
        gate_active
        and intel_model_tier == "deterministic"
        and open_positions >= max_open_positions * 0.6
    ):
        qty = _floor_scaled(qty, _DETERMINISTIC_HAIRCUT_FACTOR)

    # 5. Final invariant: never above the risk-budget allocation
    with localcontext() as ctx:
        ctx.prec = 60
        per_share = Decimal(base_planned_risk) / Decimal(base_qty)
        cap = base_qty
        if risk_budget is not None and per_share > 0:
            cap = min(
                cap, int((Decimal(risk_budget) / per_share).to_integral_value(rounding=ROUND_DOWN))
            )
        if qty > cap:
            logger.critical(
                "SIZING_INVARIANT_CLAMPED qty=%d base_qty=%d cap=%d risk_budget=%s",
                qty, base_qty, cap, risk_budget,
            )
            qty = max(0, cap)
        planned_risk = per_share * qty

    reason_final = f"BELOW_MIN_QUANTITY_FINAL:{qty}" if qty < min_quantity else None
    return EntrySizing(
        qty, planned_risk, reason_final,
        regime_factor=regime_f,
        predicted_return_counterfactual_qty=cf_qty,
        doubtful_counterfactual_qty=doubtful_cf,
    )


# ── Helpers ────────────────────────────────────────────────────────────────────

PER_SHARE = Decimal("1.70")
BUDGET = Decimal("250")


def _kw(**over: Any) -> dict[str, Any]:
    base_qty = over.pop("base_qty", 100)
    args: dict[str, Any] = dict(
        base_qty=base_qty,
        base_planned_risk=PER_SHARE * base_qty,
        risk_budget=BUDGET,
        gate_active=True,
        intel_tier="unranked",
        spy_below_sma200=False,
        vix_stress=False,
        agi_direction_multiplier=1.0,
        agi_tail_multiplier=1.0,
        predicted_return_pct=None,
        intel_model_tier="agent",
        open_positions=0,
        max_open_positions=10,
        doubtful_sizing_enabled=True,  # production default
    )
    args.update(over)
    return args


def _size(**over: Any) -> EntrySizing:
    return compute_entry_size(**_kw(**over))


def _by_id(r: EntrySizing) -> dict[str, Any]:
    return {e.lever_id: e for e in r.lever_effects}


def _real_after(e: Any) -> int:
    return e.qty_after if e.applied else e.qty_before


ORDER = [
    "doubtful_sizing", "market_regime_rule", "regime_sizing",
    "predicted_return_scaling", "model_haircut", "risk_budget_cap",
]
SOURCES = {
    "doubtful_sizing": "alt-agi", "market_regime_rule": "rule", "regime_sizing": "alt-agi",
    "predicted_return_scaling": "alt-agi", "model_haircut": "alt-agi",
    "risk_budget_cap": "rule",
}

GRID = list(itertools.product(
    [0, 3, 9, 10, 37, 100, 1001],                  # base_qty
    [True, False],                                 # gate_active
    ["approved", "doubtful", "unranked"],          # intel_tier
    [(False, False), (True, False), (False, True), (True, True)],  # spy, vix
    [1.0, 0.75, 0.25, float("nan"), 1.5],          # agi direction
    [1.0, 0.5],                                    # agi tail
    [None, 0.6, 1.2, 2.4, float("nan")],           # predicted_return_pct
    [("agent", 0), ("deterministic", 6), ("deterministic", 5)],  # model tier, open
    [True, False],                                 # doubtful_sizing_enabled
    [BUDGET, Decimal("100"), None],                # risk_budget
))


def _grid_kw(row: tuple) -> dict[str, Any]:
    (base, gate, tier, (spy, vix), d, t, pred, (model, open_), dbl, budget) = row
    return _kw(
        base_qty=base, gate_active=gate, intel_tier=tier, spy_below_sma200=spy,
        vix_stress=vix, agi_direction_multiplier=d, agi_tail_multiplier=t,
        predicted_return_pct=pred, intel_model_tier=model, open_positions=open_,
        doubtful_sizing_enabled=dbl, risk_budget=budget,
    )


def _pred_fires(kw: dict[str, Any]) -> bool:
    p = kw["predicted_return_pct"]
    return bool(kw["gate_active"] and kw["intel_tier"] == "approved" and p is not None
                and p == p and Decimal(str(p)) / _PRED_RETURN_PIVOT < 1)


def _doubtful_fires(kw: dict[str, Any]) -> bool:
    return bool(kw["gate_active"] and kw["intel_tier"] == "doubtful"
                and kw["doubtful_sizing_enabled"])


def _outcome(r: EntrySizing) -> tuple:
    return (r.quantity, r.planned_risk, r.rejection_reason, r.regime_factor,
            r.predicted_return_counterfactual_qty, r.doubtful_counterfactual_qty)


# ── 1a. Exact equivalence wherever the two newly active levers do not fire ────


def test_identical_to_pre_registry_code_when_doubtful_and_pred_levers_do_not_fire():
    assert len(GRID) > 20_000
    checked = 0
    for row in GRID:
        kw = _grid_kw(row)
        if _pred_fires(kw):
            continue
        got = compute_entry_size(**kw)
        if any("floored_at_min=true" in (e.detail or "") for e in got.lever_effects):
            # the min-quantity floor (2026-12-18): an alt-agi cut shrinks an entry down to
            # what still trades, never out of it; covered by test_ai_levers_never_cause_a_rejection
            continue
        if not _doubtful_fires(kw):
            # identical to the old production default (doubtful log-only)
            ref = _reference_compute_entry_size(**{**kw, "doubtful_sizing_enabled": False})
            assert _outcome(got) == _outcome(ref), kw
            checked += 1
        # doubtful active == the pre-existing doubtful_sizing_enabled=True path
        assert _outcome(got) == _outcome(_reference_compute_entry_size(**kw)), kw
    assert checked > 10_000


# ── 1c. AI levers never increase size, over the whole grid ────────────────────


def test_final_qty_never_above_pre_lever_qty():
    for row in GRID:
        kw = _grid_kw(row)
        got = compute_entry_size(**kw)
        old = _reference_compute_entry_size(**{**kw, "doubtful_sizing_enabled": False})
        no_ai = _reference_compute_entry_size(**{**kw, "gate_active": False})
        assert got.quantity <= max(kw["base_qty"], 0)
        # reduce-only vs trading without AI (the floor can make got > the old code's
        # AI-caused rejection, never larger than the no-AI size)
        assert got.quantity <= no_ai.quantity and old.quantity <= no_ai.quantity, kw
        assert got.planned_risk <= no_ai.planned_risk and old.planned_risk <= no_ai.planned_risk
        if kw["risk_budget"] is not None:
            assert got.planned_risk <= kw["risk_budget"]


def test_ai_levers_never_cause_a_rejection():
    """The min-quantity floor: whenever the no-AI path trades, the AI path trades too, at a
    size between the minimum and the no-AI size (reduce-only, never zeroed out)."""
    checked = 0
    for row in GRID:
        kw = _grid_kw(row)
        got = compute_entry_size(**kw)
        no_ai = _reference_compute_entry_size(**{**kw, "gate_active": False})
        if no_ai.rejection_reason is None:
            assert got.rejection_reason is None, kw
            assert min(kw.get("min_quantity", _MIN_QUANTITY), no_ai.quantity) <= got.quantity
            assert got.quantity <= no_ai.quantity, kw
            checked += 1
    assert checked > 1000


def test_kill_switch_equals_no_ai_path():
    for row in GRID[::5]:
        kw = _grid_kw(row)
        got = compute_entry_size(**kw, disabled_levers=AGI_LEVERS)
        ref = _reference_compute_entry_size(**{**kw, "gate_active": False})
        assert (got.quantity, got.planned_risk, got.rejection_reason, got.regime_factor) == (
            ref.quantity, ref.planned_risk, ref.rejection_reason, ref.regime_factor), kw
        for e in got.lever_effects:
            if e.source == "alt-agi":
                assert e.mode == "off" and not e.applied


def test_lever_chain_invariants_over_grid():
    for row in GRID[::3]:
        kw = _grid_kw(row)
        r = compute_entry_size(**kw)
        effects = r.lever_effects
        if kw["base_qty"] <= 0:
            assert effects == ()
            continue
        ids = [e.lever_id for e in effects]
        assert ids == ORDER[: len(ids)]
        if r.rejection_reason is None or r.rejection_reason.startswith("BELOW_MIN_QUANTITY_FINAL"):
            assert ids == ORDER
        assert effects[0].qty_before == kw["base_qty"]
        for prev, nxt in itertools.pairwise(effects):
            assert nxt.qty_before == _real_after(prev)
        assert _real_after(effects[-1]) == r.quantity
        for e in effects:
            assert e.source == SOURCES[e.lever_id]
            assert e.mode in {"active", "off"}  # no shadow levers any more
            assert e.qty_after <= e.qty_before  # every lever is reduce-only
            if not e.applied:
                assert e.qty_after == e.qty_before and e.factor is None
            if e.applied:
                assert e.mode == "active"
                assert (e.factor is None) == (e.lever_id == "risk_budget_cap")
            if e.source == "alt-agi" and not kw["gate_active"]:
                assert e.mode == "off"


# ── 1b / 2. Per-lever semantics and the new quantities when they fire ────────


def test_shape_is_json_serializable_with_exact_keys():
    r = _size(intel_tier="doubtful")
    d = r.lever_effects[0].as_dict()
    assert d == {
        "lever_id": "doubtful_sizing", "source": "alt-agi", "mode": "active",
        "applied": True, "qty_before": 100, "qty_after": 50, "factor": "0.5",
        "detail": "tier=doubtful",
    }
    json.dumps([e.as_dict() for e in r.lever_effects])


@pytest.mark.parametrize("gate,flag,disabled,mode,applied,qty", [
    (True, True, frozenset(), "active", True, 50),
    (True, False, frozenset(), "off", False, 100),       # ALT_AGI_DOUBTFUL_SIZING_ENABLED=false
    (True, True, frozenset({"doubtful_sizing"}), "off", False, 100),
    (False, True, frozenset(), "off", False, 100),       # gate inactive (shadow/disabled)
])
def test_doubtful_sizing(gate, flag, disabled, mode, applied, qty):
    r = _size(gate_active=gate, intel_tier="doubtful", doubtful_sizing_enabled=flag,
              disabled_levers=disabled)
    e = _by_id(r)["doubtful_sizing"]
    assert (e.mode, e.applied, e.qty_before, e.qty_after) == (mode, applied, 100, qty)
    assert r.quantity == qty
    assert r.planned_risk == PER_SHARE * qty


def test_doubtful_sizing_new_quantities_and_min_rejection():
    r = _size(base_qty=101, intel_tier="doubtful")
    assert (r.quantity, r.planned_risk) == (50, Decimal("85.00"))
    r = _size(base_qty=9, intel_tier="doubtful")      # floor(9 * 0.5) = 4 < 5 → floored at 5
    assert r.rejection_reason is None and r.quantity == 5
    e = _by_id(r)["doubtful_sizing"]
    assert (e.applied, e.qty_before, e.qty_after, e.factor) == (True, 9, 5, "0.5")
    assert e.detail is not None and "floored_at_min=true" in e.detail


def test_doubtful_sizing_untriggered_for_other_tiers():
    e = _by_id(_size(intel_tier="approved"))["doubtful_sizing"]
    assert (e.mode, e.applied, e.qty_after, e.factor) == ("active", False, 100, None)


def test_regime_rule_only_spy():
    r = _size(spy_below_sma200=True)
    rule, agi = _by_id(r)["market_regime_rule"], _by_id(r)["regime_sizing"]
    assert (rule.source, rule.mode, rule.applied, rule.qty_before, rule.qty_after, rule.factor) == (
        "rule", "active", True, 100, 50, "0.5")
    assert (agi.mode, agi.applied, agi.qty_before, agi.qty_after, agi.factor) == (
        "active", False, 50, 50, None)
    assert r.quantity == 50


def test_regime_agi_direction_binding():
    r = _size(agi_direction_multiplier=0.75)
    rule, agi = _by_id(r)["market_regime_rule"], _by_id(r)["regime_sizing"]
    assert (rule.applied, rule.qty_after) == (False, 100)
    assert (agi.source, agi.mode, agi.applied, agi.qty_before, agi.qty_after, agi.factor) == (
        "alt-agi", "active", True, 100, 75, "0.75")
    assert agi.detail == "direction=0.75,tail=1,rule_factor=1"
    assert r.quantity == 75


def test_regime_agi_not_binding_when_rule_already_at_floor():
    r = _size(vix_stress=True, agi_direction_multiplier=0.75, agi_tail_multiplier=0.5)
    rule, agi = _by_id(r)["market_regime_rule"], _by_id(r)["regime_sizing"]
    assert (rule.applied, rule.qty_after) == (True, 50)
    # alt-agi asked for 0.5, but the rule already gave 0.5: removing alt-agi changes nothing
    assert (agi.applied, agi.qty_before, agi.qty_after) == (False, 50, 50)


def test_regime_agi_floored_and_rounding():
    r = _size(agi_tail_multiplier=0.25)
    agi = _by_id(r)["regime_sizing"]
    assert (agi.applied, agi.qty_after, agi.factor) == (True, 50, "0.5")
    r = _size(base_qty=37, agi_direction_multiplier=0.75)
    assert (_by_id(r)["regime_sizing"].qty_after, r.quantity) == (27, 27)  # floor(37*0.75)


def test_regime_agi_disabled_keeps_rule():
    r = _size(spy_below_sma200=True, agi_direction_multiplier=0.5,
              disabled_levers=frozenset({"regime_sizing"}))
    by = _by_id(r)
    assert (by["market_regime_rule"].applied, by["market_regime_rule"].qty_after) == (True, 50)
    assert (by["regime_sizing"].mode, by["regime_sizing"].applied) == ("off", False)
    r = _size(agi_direction_multiplier=0.5, disabled_levers=frozenset({"regime_sizing"}))
    assert r.quantity == 100


@pytest.mark.parametrize("pred,qty,applied,factor", [
    (0.6, 80, True, "0.8"),      # 0.4 → clamped to the 0.8 floor
    (1.2, 80, True, "0.8"),      # 1.2 / 1.5 = 0.8
    (1.35, 90, True, "0.9"),
    (1.5, 100, False, None),     # scale 1: nothing to reduce
    (2.4, 100, False, None),     # scale 1.2: never upsized
    (float("nan"), 100, False, None),
    (None, 100, False, None),
])
def test_predicted_return_scaling_reduce_only(pred, qty, applied, factor):
    r = _size(intel_tier="approved", predicted_return_pct=pred)
    e = _by_id(r)["predicted_return_scaling"]
    assert (e.mode, e.applied, e.qty_before, e.qty_after, e.factor) == (
        "active", applied, 100, qty, factor)
    assert r.quantity == qty and r.planned_risk == PER_SHARE * qty


def test_predicted_return_scaling_only_for_approved_and_switchable():
    assert _size(intel_tier="unranked", predicted_return_pct=0.6).quantity == 100
    r = _size(intel_tier="approved", predicted_return_pct=0.6,
              disabled_levers=frozenset({"predicted_return_scaling"}))
    assert r.quantity == 100 and _by_id(r)["predicted_return_scaling"].mode == "off"
    assert r.predicted_return_counterfactual_qty == 80  # still logged
    r = _size(gate_active=False, intel_tier="approved", predicted_return_pct=0.6)
    assert r.quantity == 100 and _by_id(r)["predicted_return_scaling"].mode == "off"


@pytest.mark.parametrize("gate,open_,disabled,mode,applied,qty", [
    (True, 6, frozenset(), "active", True, 85),
    (True, 5, frozenset(), "active", False, 100),     # below 60% deployed
    (True, 6, frozenset({"model_haircut"}), "off", False, 100),
    (False, 6, frozenset(), "off", False, 100),
])
def test_model_haircut(gate, open_, disabled, mode, applied, qty):
    r = _size(gate_active=gate, intel_model_tier="deterministic", open_positions=open_,
              disabled_levers=disabled)
    e = _by_id(r)["model_haircut"]
    assert (e.source, e.mode, e.applied, e.qty_before, e.qty_after) == (
        "alt-agi", mode, applied, 100, qty)
    assert r.quantity == qty


def test_risk_budget_cap_recorded_as_rule():
    r = _size(risk_budget=Decimal("100"))  # 100 / 1.70 → cap 58
    e = _by_id(r)["risk_budget_cap"]
    assert (e.source, e.mode, e.applied, e.qty_before, e.qty_after, e.detail) == (
        "rule", "active", True, 100, 58, "cap=58")
    assert r.quantity == 58


def test_combination_sequential_order():
    kw = dict(intel_tier="doubtful", agi_direction_multiplier=0.75,
              intel_model_tier="deterministic", open_positions=6)
    r = _size(**kw)
    chain = [(e.lever_id, e.applied, e.qty_before, e.qty_after) for e in r.lever_effects]
    assert chain == [
        ("doubtful_sizing", True, 100, 50),
        ("market_regime_rule", False, 50, 50),
        ("regime_sizing", True, 50, 37),          # floor(50 * 0.75)
        ("predicted_return_scaling", False, 37, 37),
        ("model_haircut", True, 37, 31),          # floor(37 * 0.85)
        ("risk_budget_cap", False, 31, 31),
    ]
    assert r.quantity == 31 == _reference_compute_entry_size(
        **_kw(**kw, doubtful_sizing_enabled=True)).quantity
    r = _size(intel_tier="approved", predicted_return_pct=1.2, spy_below_sma200=True)
    chain = [(e.lever_id, e.applied, e.qty_after) for e in r.lever_effects]
    assert chain[1:4] == [("market_regime_rule", True, 50), ("regime_sizing", False, 50),
                          ("predicted_return_scaling", True, 40)]
    assert r.quantity == 40


def test_rejection_truncates_lever_list():
    r = _size(base_qty=9, spy_below_sma200=True)
    assert r.rejection_reason == "BELOW_MIN_QUANTITY_BEAR_REGIME:4"
    assert [e.lever_id for e in r.lever_effects] == ORDER[:3]
    # an alt-agi cut below the minimum is floored, not a rejection: floor(6 * 0.8) = 4 → 5
    r = _size(base_qty=6, intel_tier="approved", predicted_return_pct=0.6)
    assert r.rejection_reason is None and r.quantity == 5
    assert [e.lever_id for e in r.lever_effects] == ORDER


# ── Kill switch and per-lever disable (config, read at session start) ─────────


@pytest.mark.parametrize("enabled,disabled,doubtful,expected", [
    (True, "", True, frozenset()),
    (False, "", True, AGI_LEVERS),
    (True, "model_haircut, regime_sizing", True, frozenset({"model_haircut", "regime_sizing"})),
    (True, "model_haircut,not_a_lever", True, frozenset({"model_haircut"})),
    (True, "", False, frozenset({"doubtful_sizing"})),
    (True, "market_regime_rule", True, frozenset()),  # rule levers cannot be disabled
])
def test_disabled_agi_levers(monkeypatch, enabled, disabled, doubtful, expected):
    from app.config import settings
    from app.orb_utilities import disabled_agi_levers

    monkeypatch.setattr(settings, "ALT_AGI_LEVERS_ENABLED", enabled)
    monkeypatch.setattr(settings, "ALT_AGI_LEVERS_DISABLED", disabled)
    monkeypatch.setattr(settings, "ALT_AGI_DOUBTFUL_SIZING_ENABLED", doubtful)
    assert disabled_agi_levers() == expected


def test_config_defaults_levers_active():
    from app.config import Settings

    fields = Settings.model_fields
    assert fields["ALT_AGI_DOUBTFUL_SIZING_ENABLED"].default is True
    assert fields["ALT_AGI_LEVERS_ENABLED"].default is True
    assert fields["ALT_AGI_LEVERS_DISABLED"].default == ""


def test_run_session_reads_lever_config_at_start():
    import inspect

    from app import orb_worker

    src = inspect.getsource(orb_worker.run_session)
    assert "agi_levers_disabled=disabled_agi_levers()" in src


# ── 3. Persistence ────────────────────────────────────────────────────────────


def _mock_session_factory():
    db = AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx), db


async def _persist(factory: Any, **over: Any) -> None:
    from app import orb_persist_entry

    sess = ORBSessionState(session_id="sid-lever", session_date=date(2026, 12, 16))
    kw: dict[str, Any] = dict(
        session_id="sid-lever", signal_id=None, account_id="acct-synthetic", symbol="ZZLV",
        intelligence_tier="doubtful", consumption_result="GATE_DOUBTFUL",
        baseline_quantity=100, actual_quantity=100, candidate_snapshot_id=None,
        candidate_content_digest=None, session=sess,
    )
    kw.update(over)
    with patch.object(orb_persist_entry, "_sessions", factory):
        await orb_persist_entry._persist_attribution_safe(**kw)


async def test_persist_writes_lever_effects_column():
    factory, db = _mock_session_factory()
    effects = [e.as_dict() for e in _size(intel_tier="doubtful").lever_effects]
    await _persist(factory, lever_effects=effects)
    sql, params = str(db.execute.await_args.args[0]), db.execute.await_args.args[1]
    assert "lever_effects" in sql and "CAST(:lever_effects AS jsonb)" in sql
    assert json.loads(params["lever_effects"]) == effects
    assert params["baseline_qty"] == 100 and params["actual_qty"] == 100


async def test_persist_writes_intelligence_tier_column():
    """The typed intelligence_tier column (0068) is populated, not only reason_code."""
    factory, db = _mock_session_factory()
    await _persist(factory)
    sql, params = str(db.execute.await_args.args[0]), db.execute.await_args.args[1]
    assert "intelligence_tier" in sql and ":intelligence_tier" in sql
    assert params["intelligence_tier"] == "doubtful"
    assert params["reason_code"] == "doubtful"


async def test_persist_defaults_lever_effects_to_empty_list():
    factory, db = _mock_session_factory()
    await _persist(factory)
    assert db.execute.await_args.args[1]["lever_effects"] == "[]"


async def _run_breakout_to_attribution(sess: ORBSessionState) -> dict[str, Any]:
    from contextlib import asynccontextmanager

    from app import orb_entry

    sess.intel_tier["ZZLV"] = "doubtful"
    sess.intel_consumer = MagicMock(gate_active=True, enabled=True)
    sess.new_entries_open = False  # stop at the late block, after attribution is scheduled
    db = MagicMock()
    db.execute = AsyncMock()
    db.scalar = AsyncMock(return_value=None)

    class _F:
        @asynccontextmanager
        async def begin(self):
            yield db

    cand = {"symbol": "ZZLV", "entry_limit": Decimal("20.10"), "or_high": Decimal("20.00"),
            "stop_reference": Decimal("19.00")}
    alloc = MagicMock(quantity=100, effective_equity=Decimal("100000"))
    now = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    attr = AsyncMock()
    with patch.object(orb_entry, "_sessions", _F()), \
         patch.object(orb_entry, "_check_symbol_exclusion", AsyncMock(return_value=True)), \
         patch.object(orb_entry, "_check_entry_preconditions", return_value=None), \
         patch.object(orb_entry, "check_entry_allowed", AsyncMock(return_value=None)), \
         patch.object(orb_entry, "_fetch_and_classify_quote",
                      AsyncMock(return_value=(False, "limit", Decimal("20.05")))), \
         patch.object(orb_entry, "entry_cutoff_too_close", return_value=False), \
         patch.object(orb_entry, "_compute_entry_allocation",
                      AsyncMock(return_value=(alloc, Decimal("170")))), \
         patch.object(orb_entry, "_insert_entry_to_db", AsyncMock()), \
         patch.object(orb_entry, "_persist_attribution_safe", attr), \
         patch.object(orb_entry, "_abort_entry_before_submit", AsyncMock()) as abort:
        await orb_entry.process_breakout_signal(
            "sid-lever", cand, Decimal("20.05"), now, now,
            AccountState(id="acct-synthetic", account_number="X", equity=Decimal("100000"),
                         cash=Decimal("100000"), buying_power=Decimal("400000")),
            AsyncMock(), now.replace(hour=21), now, session=sess,
        )
        for t in list(sess.attribution_tasks):
            await t
    abort.assert_awaited_once()
    return attr.call_args.kwargs


async def test_process_breakout_passes_lever_effects_and_session_to_attribution():
    sess = ORBSessionState(session_id="sid-lever", session_date=date(2026, 12, 16))
    kw = await _run_breakout_to_attribution(sess)
    assert kw["session"] is sess
    ids = [e["lever_id"] for e in kw["lever_effects"]]
    assert ids == ORDER
    doubtful = kw["lever_effects"][0]
    assert (doubtful["mode"], doubtful["applied"], doubtful["qty_after"]) == ("active", True, 50)
    assert kw["baseline_quantity"] == 100 and kw["actual_quantity"] == 50


async def test_process_breakout_honours_session_lever_kill_switch():
    sess = ORBSessionState(session_id="sid-lever", session_date=date(2026, 12, 16),
                           agi_levers_disabled=AGI_LEVERS)
    kw = await _run_breakout_to_attribution(sess)
    assert kw["actual_quantity"] == 100
    assert all(e["mode"] == "off" for e in kw["lever_effects"] if e["source"] == "alt-agi")


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"),
                    reason="needs TEST_DATABASE_URL (Postgres at alembic head)")
async def test_persist_lever_effects_roundtrip_db():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    sid = f"lever-test-{uuid.uuid4().hex[:8]}"
    # The unit-test CI job provides an empty Postgres (no migrations run);
    # only exercise the round trip against a DB that is actually at head.
    async with engine.connect() as conn:
        migrated = (await conn.execute(text(
            "SELECT to_regclass('orb_decision_attribution') IS NOT NULL"
        ))).scalar()
    if not migrated:
        await engine.dispose()
        pytest.skip("TEST_DATABASE_URL is not migrated to alembic head")
    try:
        async with engine.begin() as conn:
            await conn.execute(text(
                "INSERT INTO orb_sessions (id, session, strategy_version, config_digest, feed, scope)"
                " VALUES (:id, :d, 'ALT-ORB-01.test', 'digest-test', 'iex', :id)"
            ), {"id": sid, "d": date(2026, 12, 16)})
        effects = [e.as_dict() for e in _size(agi_direction_multiplier=0.75).lever_effects]
        await _persist(async_sessionmaker(engine), session_id=sid, lever_effects=effects)
        await _persist(async_sessionmaker(engine), session_id=sid, symbol="ZZNO")
        async with engine.connect() as conn:
            rows = dict((await conn.execute(text(
                "SELECT symbol, lever_effects FROM orb_decision_attribution WHERE session_id=:s"
            ), {"s": sid})).all())
        assert rows["ZZLV"] == effects
        assert rows["ZZNO"] == []
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM orb_decision_attribution WHERE session_id=:s"),
                               {"s": sid})
            await conn.execute(text("DELETE FROM orb_sessions WHERE id=:s"), {"s": sid})
        await engine.dispose()


# ── 4. Export ─────────────────────────────────────────────────────────────────


def _export_db(has_column: bool, lever_raw: Any):
    sess_row = MagicMock(id="sid-lever", session=date(2026, 12, 16),
                         strategy_version="ALT-ORB-01.1.0.0", config_digest="d",
                         feed="iex", scope="paper", frozen_at=None)
    attr_row = MagicMock(
        id="dec-1", signal_id="sig-1", symbol="ZZLV", candidate_snapshot_id=None,
        intelligence_ids_considered=[], intelligence_receipt_time=None,
        decision_timestamp=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
        policy_id="P", policy_version="1", baseline_quantity=100, shadow_quantity=50,
        actual_quantity=100, consumption_result="GATE_DOUBTFUL", reason_code="doubtful",
        intelligence_tier="doubtful", watchlist_included=True, lever_effects=lever_raw,
    )
    seen: list[str] = []

    async def _execute(stmt: Any, params: Any = None) -> Any:
        sql = str(stmt)
        seen.append(sql)
        res = MagicMock()
        if "information_schema.columns" in sql:
            res.scalar.return_value = 1 if has_column else None
        elif "FROM orb_sessions" in sql:
            res.fetchone.return_value = sess_row
        elif "FROM orb_decision_attribution d" in sql:
            res.fetchall.return_value = [attr_row]
        return res

    db = MagicMock()
    db.execute = _execute
    return db, seen


async def test_decision_export_includes_lever_effects():
    from app.routers.intelligence_export import decision_attribution_snapshot

    effects = [e.as_dict() for e in _size(intel_tier="doubtful").lever_effects]
    for raw in (effects, json.dumps(effects)):  # JSONB decoded or as text
        db, seen = _export_db(True, raw)
        out = await decision_attribution_snapshot(session_id="sid-lever", db=db)
        dec = out["payload"]["decisions"][0]
        assert dec["lever_effects"] == effects
        assert dec["actual_quantity"] == 100 and dec["intelligence_tier"] == "doubtful"
        assert any("d.lever_effects" in s for s in seen)


async def test_decision_export_pre_0079_schema_exports_empty_list():
    from app.routers.intelligence_export import decision_attribution_snapshot

    db, seen = _export_db(False, None)
    out = await decision_attribution_snapshot(session_id="sid-lever", db=db)
    assert out["payload"]["decisions"][0]["lever_effects"] == []
    assert not any("lever_effects" in s for s in seen if "information_schema" not in s)


# ── 5. Eligibility exclusion veto ─────────────────────────────────────────────


def test_eligibility_rejection_reason_codes():
    from app.orb_risk import eligibility_rejection_reason

    assert eligibility_rejection_reason(["SPLIT_WITHIN_2_SESSIONS", "EX_DIVIDEND_TODAY"]) == (
        "ELIGIBILITY_EXCLUDED:EX_DIVIDEND_TODAY,SPLIT_WITHIN_2_SESSIONS")
    assert eligibility_rejection_reason(["HALTED"]) == "ELIGIBILITY_EXCLUDED:HALTED"
    assert eligibility_rejection_reason([]) == "ELIGIBILITY_EXCLUDED"
    assert eligibility_rejection_reason(None) == "ELIGIBILITY_EXCLUDED"


async def test_eligibility_veto_is_persisted_as_signal_rejection():
    from app import orb_entry, orb_risk
    from app.orb_risk import KillSwitch

    sess = ORBSessionState(session_id="sid-lever", session_date=date(2026, 12, 16))
    sess.eligibility_excluded = {"ZZEX": ["HALTED"]}
    cand = {"symbol": "ZZEX", "entry_limit": Decimal("20.10"), "or_high": Decimal("20.00"),
            "stop_reference": Decimal("19.00")}
    now = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    alloc = AsyncMock()
    with patch.object(orb_entry, "_check_symbol_exclusion", AsyncMock(return_value=True)), \
         patch.object(orb_entry, "_check_entry_preconditions", return_value=None), \
         patch.object(orb_risk, "read_kill_switch", AsyncMock(return_value=KillSwitch())), \
         patch.object(orb_risk, "is_macro_blackout_day", return_value=None), \
         patch.object(orb_entry, "_compute_entry_allocation", alloc), \
         patch.object(orb_entry, "_persist_signal_rejection", AsyncMock()) as rej:
        await orb_entry.process_breakout_signal(
            "sid-lever", cand, Decimal("20.05"), now, now,
            AccountState(id="A", account_number="A", equity=Decimal("100000"),
                         cash=Decimal("100000"), buying_power=Decimal("400000")),
            AsyncMock(), now.replace(hour=21), now, session=sess,
        )
    assert rej.call_args.args[-1] == "ELIGIBILITY_EXCLUDED:HALTED"
    alloc.assert_not_awaited()


async def test_eligibility_lever_disabled_lets_entry_through_gate():
    from app.orb_risk import KillSwitch, check_entry_allowed
    from app.orb_session import eligibility_exclusions_enabled

    sess = ORBSessionState(session_id="sid-lever", session_date=date(2026, 12, 16),
                           agi_levers_disabled=frozenset({"eligibility_exclusion"}))
    sess.eligibility_excluded = {"ZZEX": ["HALTED"]}
    account = AccountState(id="A", account_number="A", equity=Decimal("100000"),
                           cash=Decimal("100000"), buying_power=Decimal("400000"))
    with patch("app.orb_risk.read_kill_switch", AsyncMock(return_value=KillSwitch())), \
         patch("app.orb_risk.is_macro_blackout_day", return_value=None):
        assert await check_entry_allowed("ZZEX", account, sess) is None
    assert eligibility_exclusions_enabled(sess) is False
    assert eligibility_exclusions_enabled(
        ORBSessionState(session_id="s", session_date=date(2026, 12, 16))) is True
