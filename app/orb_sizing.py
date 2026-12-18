"""ORB entry sizing — post-allocation size modifiers (the AI levers) and their attribution.

Pure code, no I/O: ``compute_entry_size`` turns the capital allocation into the final
entry quantity and records what every lever did. Re-exported by ``app.orb_entry`` (the
historic home of these names), so ``app.orb_entry.compute_entry_size`` still resolves.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Any

import structlog

from app.orb_utilities import (
    LEVER_DOUBTFUL_SIZING,
    LEVER_MODEL_HAIRCUT,
    LEVER_PREDICTED_RETURN_SCALING,
    LEVER_REGIME_SIZING,
)

logger = structlog.get_logger(__name__)

_MIN_QUANTITY = 5  # Minimum economically meaningful position size (shares)


# ── Position-size modifiers ────────────────────────────────────────────────────
#
# Principle: every modifier applied after orb_portfolio.allocate() may only REDUCE
# size. alloc.quantity is already the binding minimum of the per-trade risk budget,
# portfolio risk, cash, symbol notional, gross notional and liquidity constraints,
# and the buying-power check ran against it. Anything that upsizes it silently
# breaches all of those. Intelligence-derived modifiers (alt-agi levers) apply only when
# the gate is active (active_paper) and the lever is enabled; shadow/disabled consumer
# modes must not change execution.

_DOUBTFUL_FACTOR = Decimal("0.5")
_SPY_BELOW_SMA200_FACTOR = Decimal("0.5")
_VIX_STRESS_FACTOR = Decimal("0.5")
_REGIME_HAIRCUT_FLOOR = Decimal("0.5")
_DETERMINISTIC_HAIRCUT_FACTOR = Decimal("0.85")
# predicted_return_pct: applied reduce-only (scale clamped to <= 1) — see compute_entry_size.
_PRED_RETURN_PIVOT = Decimal("1.5")
_PRED_RETURN_MIN_SCALE = Decimal("0.8")
_PRED_RETURN_MAX_SCALE = Decimal("1.2")


# ── Lever attribution (AI lever registry, phase 1a) ─────────────────────────────
#
# Every post-allocation modifier is a "lever". compute_entry_size records, per entry
# decision, what each lever did against what would have happened without it, so
# alt-agi can measure whether each of its levers helps. Recording never changes the
# quantity.
#
# source="alt-agi": the effect comes from alt-agi output (an AI lever, ids and the
#   kill switch in orb_utilities). These may only reduce risk or select within the
#   rules: every factor is clamped to <= 1.
# source="rule":    a deterministic market or risk rule, recorded for completeness and
#   never switched off by the AI lever kill switch.

LEVER_SOURCE_AGI = "alt-agi"
LEVER_SOURCE_RULE = "rule"
LEVER_MARKET_REGIME_RULE = "market_regime_rule"
LEVER_RISK_BUDGET_CAP = "risk_budget_cap"


@dataclass(frozen=True)
class LeverEffect:
    """What one lever did to one entry decision.

    qty_before/qty_after follow the real sequential application order: qty_before is
    the real quantity when the lever was evaluated. For an applied lever qty_after is
    the new real quantity. For an off or untriggered lever qty_after == qty_before and
    the real quantity is unchanged (applied=False). mode "shadow" is part of the
    schema but no lever uses it today (all alt-agi levers are active or off).
    """

    lever_id: str
    source: str  # LEVER_SOURCE_AGI | LEVER_SOURCE_RULE
    mode: str  # "active" | "shadow" | "off"
    applied: bool
    qty_before: int
    qty_after: int
    factor: str | None = None
    detail: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "lever_id": self.lever_id,
            "source": self.source,
            "mode": self.mode,
            "applied": self.applied,
            "qty_before": self.qty_before,
            "qty_after": self.qty_after,
            "factor": self.factor,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class EntrySizing:
    """Result of compute_entry_size(). rejection_reason is set iff the entry is rejected.

    lever_effects lists the levers in evaluation order. A rejected sizing ends the list
    at the lever whose step rejected it; later levers were never evaluated.
    """

    quantity: int
    planned_risk: Decimal
    rejection_reason: str | None = None
    regime_factor: Decimal = Decimal("1")
    predicted_return_counterfactual_qty: int | None = None
    doubtful_counterfactual_qty: int | None = None
    lever_effects: tuple[LeverEffect, ...] = ()


def _agi_floor(qty_before: int, cut_qty: int, floor_qty: int) -> tuple[int, bool]:
    """An alt-agi lever may shrink an entry down TO ``floor_qty`` (the minimum tradable
    size, or for a cut ahead of the regime rule the smallest size that still clears the
    minimum after it), never out of the trade: (quantity, floored). Reduce-only either way
    (result <= qty_before). Already below the floor: no cut at all, so any rejection comes
    from the strategy's own rules (regime rule, risk cap) with their reason."""
    if cut_qty >= floor_qty:
        return cut_qty, False
    if qty_before <= floor_qty:
        return qty_before, qty_before != cut_qty
    return floor_qty, True


def _floor_note(detail: str, floored: bool) -> str:
    """Lever detail, marked when the min-quantity floor (``_agi_floor``) applied."""
    return f"{detail},floored_at_min=true" if floored else detail


def _min_before_rule(min_quantity: int, spy_below_sma200: bool, vix_stress: bool) -> int:
    """Smallest pre-regime-rule size whose rule-scaled size still reaches min_quantity."""
    rule_f = max(_REGIME_HAIRCUT_FLOOR, min(
        _SPY_BELOW_SMA200_FACTOR if spy_below_sma200 else Decimal("1"),
        _VIX_STRESS_FACTOR if vix_stress else Decimal("1")))
    if rule_f >= 1:
        return min_quantity
    q = min_quantity
    while _floor_scaled(q, rule_f) < min_quantity:
        q += 1
    return q


def _floor_scaled(qty: int, factor: Decimal) -> int:
    with localcontext() as ctx:
        ctx.prec = 60
        return max(0, int((Decimal(qty) * factor).to_integral_value(rounding=ROUND_DOWN)))


def _as_factor(value: Any) -> Decimal:
    """Clamp an external multiplier into [0, 1] — intelligence can never upsize."""
    try:
        f = Decimal(str(value))
    except Exception:  # noqa: BLE001 — alt-agi input fails open (CLAUDE.md): no haircut
        logger.debug("agi_factor_unparseable value=%r — treated as 1", value)
        return Decimal("1")
    if not f.is_finite():
        return Decimal("1")
    return min(Decimal("1"), max(Decimal("0"), f))


def _pred_return_scale(predicted_return_pct: float | None) -> Decimal | None:
    """Raw scale in [0.8, 1.2]; None when there is no usable prediction."""
    if predicted_return_pct is None:
        return None
    try:
        pred = Decimal(str(predicted_return_pct))
    except Exception:  # noqa: BLE001 — alt-agi input fails open (CLAUDE.md): no scaling
        logger.debug("predicted_return_unparseable value=%r — ignored", predicted_return_pct)
        return None
    if not pred.is_finite():
        return None
    try:  # a hostile magnitude (e.g. "1e1000002") must not raise inside the entry lock
        scaled = pred / _PRED_RETURN_PIVOT
    except Exception:  # noqa: BLE001 — alt-agi input fails open (CLAUDE.md): no scaling
        logger.debug("predicted_return_unscalable value=%r — ignored", predicted_return_pct)
        return None
    return min(_PRED_RETURN_MAX_SCALE, max(_PRED_RETURN_MIN_SCALE, scaled))


def _mode(on: bool) -> str:
    return "active" if on else "off"


def _apply_doubtful_sizing(
    qty: int,
    *,
    lever_on: bool,
    gate_active: bool,
    intel_tier: str,
    min_quantity: int,
    spy_below_sma200: bool,
    vix_stress: bool,
    effects: list[LeverEffect],
) -> tuple[int, int | None]:
    """Step 1 — doubtful tier → 50%. Returns (quantity, doubtful_counterfactual_qty)."""
    doubtful_cf: int | None = None
    if gate_active and intel_tier == "doubtful":
        doubtful_cf = _floor_scaled(qty, _DOUBTFUL_FACTOR)
    doubtful_fires = lever_on and intel_tier == "doubtful"
    qty_before = qty
    floored = False
    if doubtful_fires:
        # the strategy's regime rule (step 2) still follows: floor at the smallest size that
        # clears the minimum AFTER the rule, so this AI cut can never cause the rejection
        qty, floored = _agi_floor(qty, _floor_scaled(qty, _DOUBTFUL_FACTOR),
                                  _min_before_rule(min_quantity, spy_below_sma200, vix_stress))
    effects.append(LeverEffect(
        LEVER_DOUBTFUL_SIZING, LEVER_SOURCE_AGI, _mode(lever_on),
        applied=qty != qty_before, qty_before=qty_before, qty_after=qty,
        factor=str(_DOUBTFUL_FACTOR) if qty != qty_before else None,
        detail=_floor_note(f"tier={intel_tier}", floored),
    ))
    return qty, doubtful_cf


def _regime_rejection_reason(
    spy_below_sma200: bool, vix_stress: bool, spy_f: Decimal, vix_f: Decimal, raw_regime_f: Decimal
) -> str:
    if spy_below_sma200 and spy_f == raw_regime_f:
        return "BEAR_REGIME"
    if vix_stress and vix_f == raw_regime_f:
        return "VIX_STRESS"
    return "REGIME"


def _apply_regime_haircut(
    qty: int,
    *,
    lever_on: bool,
    spy_below_sma200: bool,
    vix_stress: bool,
    agi_direction_multiplier: float,
    agi_tail_multiplier: float,
    min_quantity: int,
    effects: list[LeverEffect],
) -> tuple[int, Decimal, str | None]:
    """Step 2 — ONE regime haircut. Returns (quantity, regime_factor, rejection_reason)."""
    # SPY<SMA200, alt-agi direction (largely SPY vs SMA50/SMA200 — the same trend
    # signal), VIX stress and alt-agi elevated_tail_risk (same implied-vol family) are
    # correlated views of one market state. They are combined with min(), never
    # multiplied, and the result is floored at 0.5 so stacking can never reach 1/16.
    spy_f = _SPY_BELOW_SMA200_FACTOR if spy_below_sma200 else Decimal("1")
    vix_f = _VIX_STRESS_FACTOR if vix_stress else Decimal("1")
    agi_dir_f = _as_factor(agi_direction_multiplier) if lever_on else Decimal("1")
    agi_tail_f = _as_factor(agi_tail_multiplier) if lever_on else Decimal("1")
    raw_regime_f = min(spy_f, vix_f, agi_dir_f, agi_tail_f)
    regime_f = max(_REGIME_HAIRCUT_FLOOR, raw_regime_f)

    # Attribution: the rule-only quantity is the counterfactual without alt-agi.
    rule_f = max(_REGIME_HAIRCUT_FLOOR, min(spy_f, vix_f))
    qty_rule = _floor_scaled(qty, rule_f) if rule_f < 1 else qty
    effects.append(LeverEffect(
        LEVER_MARKET_REGIME_RULE, LEVER_SOURCE_RULE, "active", applied=rule_f < 1,
        qty_before=qty, qty_after=qty_rule,
        factor=str(rule_f) if rule_f < 1 else None,
        detail=f"spy_below_sma200={spy_below_sma200},vix_stress={vix_stress}",
    ))
    qty_regime = _floor_scaled(qty, regime_f) if regime_f < 1 else qty
    agi_binding = regime_f < rule_f
    regime_floored = False
    if agi_binding:
        # the alt-agi part of the cut may not take the entry out of the trade on its own
        qty_regime, regime_floored = _agi_floor(qty_rule, qty_regime, min_quantity)
    effects.append(LeverEffect(
        LEVER_REGIME_SIZING, LEVER_SOURCE_AGI, _mode(lever_on),
        applied=agi_binding and qty_regime != qty_rule, qty_before=qty_rule, qty_after=qty_regime,
        factor=str(regime_f) if agi_binding and qty_regime != qty_rule else None,
        detail=_floor_note(
            f"direction={_as_factor(agi_direction_multiplier)},"
            f"tail={_as_factor(agi_tail_multiplier)},rule_factor={rule_f}", regime_floored),
    ))
    if regime_f < 1:
        qty = qty_regime
        if qty < min_quantity:
            reason = _regime_rejection_reason(
                spy_below_sma200, vix_stress, spy_f, vix_f, raw_regime_f)
            return qty, regime_f, f"BELOW_MIN_QUANTITY_{reason}:{qty}"
    return qty, regime_f, None


def _apply_predicted_return_scaling(
    qty: int,
    *,
    lever_on: bool,
    gate_active: bool,
    intel_tier: str,
    predicted_return_pct: float | None,
    min_quantity: int,
    effects: list[LeverEffect],
) -> tuple[int, int | None]:
    """Step 3 — reduce-only. Returns (quantity, predicted_return_counterfactual_qty);
    the counterfactual logs the unclamped scale (as before)."""
    cf_qty: int | None = None
    scale = _pred_return_scale(predicted_return_pct) if intel_tier == "approved" else None
    if gate_active and scale is not None:
        cf_qty = _floor_scaled(qty, scale)
    pred_fires = lever_on and scale is not None and scale < 1
    qty_before = qty
    pred_floored = False
    if pred_fires:
        assert scale is not None
        qty, pred_floored = _agi_floor(qty, _floor_scaled(qty, scale), min_quantity)
    effects.append(LeverEffect(
        LEVER_PREDICTED_RETURN_SCALING, LEVER_SOURCE_AGI, _mode(lever_on),
        applied=qty != qty_before, qty_before=qty_before, qty_after=qty,
        factor=str(scale) if qty != qty_before else None,
        detail=_floor_note(
            f"tier={intel_tier},predicted_return_pct={predicted_return_pct},scale={scale}",
            pred_floored),
    ))
    return qty, cf_qty


def _apply_model_haircut(
    qty: int,
    *,
    lever_on: bool,
    intel_model_tier: str,
    open_positions: int,
    max_open_positions: int,
    min_quantity: int,
    effects: list[LeverEffect],
) -> int:
    """Step 4 — deterministic-model haircut when heavily deployed."""
    haircut_fires = (
        lever_on
        and intel_model_tier == "deterministic"
        and open_positions >= max_open_positions * 0.6
    )
    qty_before = qty
    haircut_floored = False
    if haircut_fires:
        qty, haircut_floored = _agi_floor(
            qty, _floor_scaled(qty, _DETERMINISTIC_HAIRCUT_FACTOR), min_quantity)
    effects.append(LeverEffect(
        LEVER_MODEL_HAIRCUT, LEVER_SOURCE_AGI, _mode(lever_on),
        applied=qty != qty_before, qty_before=qty_before, qty_after=qty,
        factor=str(_DETERMINISTIC_HAIRCUT_FACTOR) if qty != qty_before else None,
        detail=_floor_note(
            f"model_tier={intel_model_tier},open_positions={open_positions},"
            f"max_open_positions={max_open_positions}", haircut_floored),
    ))
    return qty


def _apply_risk_budget_cap(
    qty: int,
    *,
    base_qty: int,
    base_planned_risk: Decimal,
    risk_budget: Decimal | None,
    effects: list[LeverEffect],
) -> tuple[int, Decimal]:
    """Step 5 — final invariant: never above the risk-budget allocation.
    Returns (quantity, planned_risk)."""
    qty_before = qty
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
    effects.append(LeverEffect(
        LEVER_RISK_BUDGET_CAP, LEVER_SOURCE_RULE, "active", applied=qty != qty_before,
        qty_before=qty_before, qty_after=qty, detail=f"cap={cap}",
    ))
    return qty, planned_risk


def compute_entry_size(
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
    doubtful_sizing_enabled: bool = True,
    min_quantity: int = _MIN_QUANTITY,
    disabled_levers: frozenset[str] = frozenset(),
) -> EntrySizing:
    """Apply all post-allocation size modifiers. Pure function — no I/O.

    alt-agi levers act only when the gate is active (active_paper) and the lever is not
    in disabled_levers (ALT_AGI_LEVERS_ENABLED / ALT_AGI_LEVERS_DISABLED, read at session
    start). Rule levers always act. Order and semantics:
      1. doubtful_sizing (alt-agi): doubtful tier → 50% (unless doubtful_sizing_enabled
         is False). doubtful_counterfactual_qty keeps recording the 50% quantity.
      2. One regime haircut = max(0.5, min(SPY<SMA200 0.5, VIX stress 0.5,
         alt-agi direction factor, alt-agi tail factor)). Attributed as
         market_regime_rule (rule: SPY/VIX) then regime_sizing (alt-agi: the extra
         haircut its factors add over the rule; counterfactual = rule-only quantity).
      3. predicted_return_scaling (alt-agi, approved tier): scale = pred / 1.5 clamped to
         [0.8, 1.2], applied REDUCE-ONLY (only when < 1). alt-agi's value is a volatility
         measure, not a validated forecast, so it never upsizes.
         predicted_return_counterfactual_qty keeps logging the unclamped scaled quantity.
      4. model_haircut (alt-agi): 85% when alt-agi fell back to the deterministic model
         and the session already holds >= 60% of max open positions.
      5. Invariant: quantity <= base_qty and planned_risk <= base_planned_risk
         and planned_risk <= risk_budget. Clamped (and logged) if ever violated
         (recorded as risk_budget_cap, a rule).

    planned_risk is recomputed as (base_planned_risk / base_qty) * quantity, i.e.
    exact per-share risk × final shares.
    """
    if base_qty <= 0:
        return EntrySizing(0, Decimal("0"), f"BELOW_MIN_QUANTITY_FINAL:{max(base_qty, 0)}")

    def _on(lever_id: str) -> bool:
        return gate_active and lever_id not in disabled_levers

    effects: list[LeverEffect] = []

    # 1. Intelligence tier: doubtful → 50%.
    qty, doubtful_cf = _apply_doubtful_sizing(
        base_qty, lever_on=_on(LEVER_DOUBTFUL_SIZING) and doubtful_sizing_enabled,
        gate_active=gate_active, intel_tier=intel_tier, min_quantity=min_quantity,
        spy_below_sma200=spy_below_sma200, vix_stress=vix_stress, effects=effects,
    )

    # 2. ONE regime haircut (rule SPY/VIX + alt-agi direction/tail, min'd, floored at 0.5).
    qty, regime_f, regime_rejection = _apply_regime_haircut(
        qty, lever_on=_on(LEVER_REGIME_SIZING), spy_below_sma200=spy_below_sma200,
        vix_stress=vix_stress, agi_direction_multiplier=agi_direction_multiplier,
        agi_tail_multiplier=agi_tail_multiplier, min_quantity=min_quantity, effects=effects,
    )
    if regime_rejection is not None:
        return EntrySizing(
            qty, Decimal("0"), regime_rejection,
            regime_factor=regime_f, doubtful_counterfactual_qty=doubtful_cf,
            lever_effects=tuple(effects),
        )

    # 3. predicted_return_pct — reduce-only.
    qty, cf_qty = _apply_predicted_return_scaling(
        qty, lever_on=_on(LEVER_PREDICTED_RETURN_SCALING), gate_active=gate_active,
        intel_tier=intel_tier, predicted_return_pct=predicted_return_pct,
        min_quantity=min_quantity, effects=effects,
    )

    # 4. Deterministic-model haircut when heavily deployed
    qty = _apply_model_haircut(
        qty, lever_on=_on(LEVER_MODEL_HAIRCUT), intel_model_tier=intel_model_tier,
        open_positions=open_positions, max_open_positions=max_open_positions,
        min_quantity=min_quantity, effects=effects,
    )

    # 5. Final invariant: never above the risk-budget allocation
    qty, planned_risk = _apply_risk_budget_cap(
        qty, base_qty=base_qty, base_planned_risk=base_planned_risk,
        risk_budget=risk_budget, effects=effects,
    )

    reason_final = f"BELOW_MIN_QUANTITY_FINAL:{qty}" if qty < min_quantity else None
    return EntrySizing(
        qty, planned_risk, reason_final,
        regime_factor=regime_f,
        predicted_return_counterfactual_qty=cf_qty,
        doubtful_counterfactual_qty=doubtful_cf,
        lever_effects=tuple(effects),
    )
