"""ORB entry execution engine — breakout handler, signal processing, and order submission.

Orchestrates the full entry flow: on_breakout_handler → _confirm_and_enter →
process_breakout_signal. Validation and DB persistence are delegated to
orb_signal and orb_persist_entry respectively.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import (
    AccountState,
    BreakoutCallback,
    BuyIntent,
    ORBPosition,
    ORBPositionState,
    ORBSessionState,
)
from app.orb_monitor import handle_fill, reconcile_position
from app.orb_persist_entry import (
    _insert_entry_to_db,
    _persist_attribution_safe,
    _persist_signal_rejection,
    _record_bracket_submission,
)
from app.orb_risk import (
    check_entry_allowed,
    entry_blocking_degraded_reason,
    is_halted,
    mark_suspected_halt,
    read_kill_switch,
    session_pnl,
    trading_fenced,
)
from app.orb_signal import (
    _calculate_entry_limit,
    _check_daily_loss_limit,
    _check_entry_preconditions,
    _check_symbol_exclusion,
    _fetch_and_classify_quote,
    _latest_trade_price,
    _query_live_exposure,
    _worst_entry_price,
    effective_entry_ttl,
    entry_cutoff_too_close,
)
from app.orb_universe import is_sector_allowed
from app.orb_utilities import (
    LEVER_DOUBTFUL_SIZING,
    LEVER_MODEL_HAIRCUT,
    LEVER_PREDICTED_RETURN_SCALING,
    LEVER_REGIME_SIZING,
    ORDER_DEAD_STATUSES,
    ORDER_WORKING_STATUSES,
    REJECT_HALTED,
    _position_id,
    classify_broker_rejection,
)
from app.research import alt_orb, orb_portfolio

logger = __import__("structlog").get_logger(__name__)
_logger = logger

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
    except Exception:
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
    except Exception:
        return None
    if not pred.is_finite():
        return None
    try:  # a hostile magnitude (e.g. "1e1000002") must not raise inside the entry lock
        scaled = pred / _PRED_RETURN_PIVOT
    except Exception:
        return None
    return min(_PRED_RETURN_MAX_SCALE, max(_PRED_RETURN_MIN_SCALE, scaled))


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

    qty = base_qty
    effects: list[LeverEffect] = []

    # 1. Intelligence tier: doubtful → 50%.
    doubtful_on = _on(LEVER_DOUBTFUL_SIZING) and doubtful_sizing_enabled
    doubtful_cf: int | None = None
    if gate_active and intel_tier == "doubtful":
        doubtful_cf = _floor_scaled(qty, _DOUBTFUL_FACTOR)
    doubtful_fires = doubtful_on and intel_tier == "doubtful"
    qty_before = qty
    floored = False
    if doubtful_fires:
        # the strategy's regime rule (step 2) still follows: floor at the smallest size that
        # clears the minimum AFTER the rule, so this AI cut can never cause the rejection
        qty, floored = _agi_floor(qty, _floor_scaled(qty, _DOUBTFUL_FACTOR),
                                  _min_before_rule(min_quantity, spy_below_sma200, vix_stress))
    effects.append(LeverEffect(
        LEVER_DOUBTFUL_SIZING, LEVER_SOURCE_AGI, "active" if doubtful_on else "off",
        applied=qty != qty_before, qty_before=qty_before, qty_after=qty,
        factor=str(_DOUBTFUL_FACTOR) if qty != qty_before else None,
        detail=_floor_note(f"tier={intel_tier}", floored),
    ))

    # 2. ONE regime haircut. SPY<SMA200, alt-agi direction (largely SPY vs
    #    SMA50/SMA200 — the same trend signal), VIX stress and alt-agi
    #    elevated_tail_risk (same implied-vol family) are correlated views of one
    #    market state. They are combined with min(), never multiplied, and the
    #    result is floored at 0.5 so stacking can never reach 1/16.
    regime_on = _on(LEVER_REGIME_SIZING)
    spy_f = _SPY_BELOW_SMA200_FACTOR if spy_below_sma200 else Decimal("1")
    vix_f = _VIX_STRESS_FACTOR if vix_stress else Decimal("1")
    agi_dir_f = _as_factor(agi_direction_multiplier) if regime_on else Decimal("1")
    agi_tail_f = _as_factor(agi_tail_multiplier) if regime_on else Decimal("1")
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
        LEVER_REGIME_SIZING, LEVER_SOURCE_AGI, "active" if regime_on else "off",
        applied=agi_binding and qty_regime != qty_rule, qty_before=qty_rule, qty_after=qty_regime,
        factor=str(regime_f) if agi_binding and qty_regime != qty_rule else None,
        detail=_floor_note(
            f"direction={_as_factor(agi_direction_multiplier)},"
            f"tail={_as_factor(agi_tail_multiplier)},rule_factor={rule_f}", regime_floored),
    ))
    if regime_f < 1:
        qty = qty_regime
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
                lever_effects=tuple(effects),
            )

    # 3. predicted_return_pct — reduce-only. cf_qty logs the unclamped scale (as before).
    cf_qty: int | None = None
    scale = _pred_return_scale(predicted_return_pct) if intel_tier == "approved" else None
    if gate_active and scale is not None:
        cf_qty = _floor_scaled(qty, scale)
    pred_on = _on(LEVER_PREDICTED_RETURN_SCALING)
    pred_fires = pred_on and scale is not None and scale < 1
    qty_before = qty
    pred_floored = False
    if pred_fires:
        assert scale is not None
        qty, pred_floored = _agi_floor(qty, _floor_scaled(qty, scale), min_quantity)
    effects.append(LeverEffect(
        LEVER_PREDICTED_RETURN_SCALING, LEVER_SOURCE_AGI, "active" if pred_on else "off",
        applied=qty != qty_before, qty_before=qty_before, qty_after=qty,
        factor=str(scale) if qty != qty_before else None,
        detail=_floor_note(
            f"tier={intel_tier},predicted_return_pct={predicted_return_pct},scale={scale}",
            pred_floored),
    ))

    # 4. Deterministic-model haircut when heavily deployed
    haircut_on = _on(LEVER_MODEL_HAIRCUT)
    haircut_fires = (
        haircut_on
        and intel_model_tier == "deterministic"
        and open_positions >= max_open_positions * 0.6
    )
    qty_before = qty
    haircut_floored = False
    if haircut_fires:
        qty, haircut_floored = _agi_floor(
            qty, _floor_scaled(qty, _DETERMINISTIC_HAIRCUT_FACTOR), min_quantity)
    effects.append(LeverEffect(
        LEVER_MODEL_HAIRCUT, LEVER_SOURCE_AGI, "active" if haircut_on else "off",
        applied=qty != qty_before, qty_before=qty_before, qty_after=qty,
        factor=str(_DETERMINISTIC_HAIRCUT_FACTOR) if qty != qty_before else None,
        detail=_floor_note(
            f"model_tier={intel_model_tier},open_positions={open_positions},"
            f"max_open_positions={max_open_positions}", haircut_floored),
    ))

    # 5. Final invariant: never above the risk-budget allocation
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

    reason_final = f"BELOW_MIN_QUANTITY_FINAL:{qty}" if qty < min_quantity else None
    return EntrySizing(
        qty, planned_risk, reason_final,
        regime_factor=regime_f,
        predicted_return_counterfactual_qty=cf_qty,
        doubtful_counterfactual_qty=doubtful_cf,
        lever_effects=tuple(effects),
    )


def _sess() -> ORBSessionState:
    """Module-local alias to orb_worker._sess() for the backward-compat fallback."""
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


async def on_breakout_handler(event: Any, ctx: BreakoutCallback) -> None:
    """Handle a breakout event from the IEX stream. Externally callable replacement
    for the former _on_breakout closure. Uses BreakoutCallback instead of captured
    closure variables. Called via lambda from ORBStream on_breakout callback.
    """
    if not ctx.session.new_entries_open or not ctx.is_finalized():
        return
    if ctx.session.entries_halt_reason or is_halted(ctx.session, event.symbol):
        return

    cand = next((c for c in ctx.session.candidates if c["symbol"] == event.symbol), None)
    if not cand:
        return

    if not is_sector_allowed(cand, ctx.session.sector_sma_state):
        return

    sym = cand["symbol"]
    if sym not in ctx.session.pending_confirmations and sym not in ctx.session.session_entries:
        ctx.session.pending_confirmations[sym] = asyncio.create_task(
            _confirm_and_enter(
                sym=sym,
                session_id=ctx.session.session_id,
                candidate=cand,
                trigger_price=event.trigger_price,
                trigger_time=event.trigger_time,
                executor=ctx.executor,
                session_close=ctx.session_close,
                finalized_at=ctx.finalized_at
                or datetime.now(UTC),  # always set before breakouts fire
                session=ctx.session,
            ),
            name=f"confirm-{sym}",
        )
        logger.info("confirmation_pending symbol=%s — waiting 60s", sym)


async def _check_relative_strength(
    sym: str,
    candidate: dict[str, Any],
    latest_price: Decimal,
    spy_prior_close: Decimal,
    resolved_feed: str,
    executor: Executor,
) -> bool:
    """Return True if the stock shows relative weakness vs SPY (signal should be rejected).

    Checks that the stock's move from prior close is not lagging SPY by more than 0.5%.
    Uses a tolerance to avoid rejecting legitimate catalyst stocks on broad gap-up mornings
    where SPY is already up 1-2% and many valid setups appear to lag.

    Returns False (not weak) on any data failure — fail-open to avoid silently
    discarding confirmed breakouts due to quote issues.
    """
    _RS_TOLERANCE = Decimal("0.005")  # 0.5% slack
    try:
        spy_last = await _latest_trade_price("SPY", resolved_feed, executor)
        stock_prior = candidate.get("prior_close")
        if spy_last is not None and stock_prior and Decimal(str(stock_prior)) > 0:
            stock_move = (latest_price - Decimal(str(stock_prior))) / Decimal(str(stock_prior))
            spy_move = (spy_last - spy_prior_close) / spy_prior_close
            if stock_move < spy_move - _RS_TOLERANCE:
                logger.info(
                    "confirmation_rejected symbol=%s reason=RELATIVE_WEAKNESS "
                    "stock_move=%.4f spy_move=%.4f tolerance=%.4f",
                    sym,
                    float(stock_move),
                    float(spy_move),
                    float(_RS_TOLERANCE),
                )
                return True
    except Exception as exc:
        logger.debug("relative_strength_check_failed symbol=%s err=%s — proceeding", sym, exc)
    return False


async def _confirm_and_enter(
    sym: str,
    session_id: str,
    candidate: dict[str, Any],
    trigger_price: Decimal,
    trigger_time: datetime,
    executor: Executor,
    session_close: datetime,
    finalized_at: datetime,
    session: ORBSessionState | None = None,
) -> None:
    """Wait 60 seconds then confirm price is still above OR high before entering.

    If price drops back to or below the OR high within the confirmation window,
    the signal is discarded as a false breakout. Also rejects on relative weakness
    vs SPY (stock lagging SPY by more than 0.5% from prior close).
    """
    sess = session if session is not None else _sess()
    confirm_secs = int(alt_orb.RULE_MANIFEST["candle_confirm_seconds"][0])
    await asyncio.sleep(confirm_secs)
    sess.pending_confirmations.pop(sym, None)

    if not sess.new_entries_open:
        logger.info("confirmation_expired symbol=%s reason=ENTRY_WINDOW_CLOSED", sym)
        return

    or_high = candidate["or_high"]
    last = await _latest_trade_price(sym, sess.resolved_feed, executor)
    if last is None:
        logger.info("confirmation_failed symbol=%s reason=NO_FRESH_LAST_TRADE", sym)
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, "LAST_TRADE_UNAVAILABLE",
            session=sess,
        )
        return
    latest_price = last

    if latest_price <= or_high:
        logger.info(
            "confirmation_failed symbol=%s latest=%.4f or_high=%.4f — false breakout discarded",
            sym,
            float(latest_price),
            float(or_high),
        )
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, "CANDLE_CLOSE_REJECTED",
            session=sess,
        )
        return

    spy_prior = sess.spy_prior_close
    if spy_prior is not None and spy_prior > 0:
        is_weak = await _check_relative_strength(
            sym, candidate, latest_price, spy_prior, sess.resolved_feed, executor
        )
        if is_weak:
            await _persist_signal_rejection(
                session_id, candidate, trigger_price, trigger_time, "RELATIVE_WEAKNESS",
                session=sess,
            )
            return

    # Breakout confirmed — cap trigger at entry_limit so PRICE_EXCEEDS_LIMIT guard
    # in process_breakout_signal is satisfied without preventing a valid retest entry.
    entry_lim = candidate.get("entry_limit")
    confirmed_trigger = latest_price if (not entry_lim or latest_price <= entry_lim) else entry_lim
    logger.info(
        "confirmation_passed symbol=%s latest=%.4f or_high=%.4f entry_limit=%s trigger=%.4f",
        sym,
        float(latest_price),
        float(or_high),
        str(entry_lim),
        float(confirmed_trigger),
    )
    account_now = await executor.get_account()
    await process_breakout_signal(
        session_id,
        candidate,
        trigger_price=confirmed_trigger,
        trigger_time=trigger_time,
        observed_at=datetime.now(UTC),
        account=account_now,
        executor=executor,
        session_close=session_close,
        finalized_at=finalized_at,
        session=sess,
    )


async def _compute_entry_allocation(
    db: AsyncSession,
    session_id: str,
    sym: str,
    entry_limit: Decimal,
    stop_ref: Decimal,
    candidate: dict[str, Any],
    account: AccountState,
    trigger_price: Decimal,
    trigger_time: datetime,
    sess: ORBSessionState,
) -> tuple[Any, Decimal] | None:
    """Compute position size and validate trading guards inside the advisory lock.

    Queries live exposure, runs capital allocation, enforces zero-quantity and live
    trading guards. Persists a signal rejection and returns None on any failure so
    the caller can return immediately without further processing.

    Returns (alloc, planned_risk) on success; None if the signal was rejected.
    Must be called inside an open DB transaction (advisory lock is already held).
    """
    open_risk, gross_used, sym_used = await _query_live_exposure(db, session_id, sym)

    # M7: Broker cash only drops when an entry FILLS — not for reserved slots nor for buy
    # orders still working. Deduct the unfilled notional of every non-terminal position so
    # q_cash cannot over-allocate against cash already promised to open entry orders.
    _reserved_rows = (
        (
            await db.execute(
                text("""SELECT planned_entry_price,
                               GREATEST(planned_quantity - coalesce(actual_quantity, 0), 0)
                                   AS planned_quantity
                        FROM orb_positions
                        WHERE session_id=:sid
                          AND state IN ('RESERVED','SUBMITTED','RECOVERING','PROTECTED')"""),
                {"sid": session_id},
            )
        )
        .mappings()
        .all()
    )
    with localcontext() as _rctx:
        _rctx.prec = 60
        _reserved_notional = sum(
            (Decimal(str(r["planned_entry_price"])) * int(r["planned_quantity"]) for r in _reserved_rows),
            Decimal("0"),
        )
    _cash_free = max(Decimal("0"), Decimal(str(account.cash)) - _reserved_notional)

    with localcontext() as ctx:
        ctx.prec = 60
        alloc = orb_portfolio.allocate(
            equity=account.equity,
            cash_free=_cash_free,
            open_risk_usd=open_risk,
            symbol_used_usd=sym_used,
            gross_used_usd=gross_used,
            worst_entry_price=entry_limit,
            stop_price=stop_ref,
            or_volume=candidate.get("liquidity_volume") or candidate["or_volume"],
            capital_ceiling=settings.ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD,
        )

    if alloc.quantity <= 0:
        logger.info(
            "signal_rejected symbol=%s reason=ZERO_QUANTITY binding=%s",
            sym,
            alloc.binding_constraint,
        )
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time,
            f"ZERO_QUANTITY:{alloc.binding_constraint}",
            session=sess,
        )
        return None

    if alloc.quantity < _MIN_QUANTITY:
        logger.info(
            "signal_rejected symbol=%s reason=BELOW_MIN_QUANTITY qty=%d binding=%s",
            sym, alloc.quantity, alloc.binding_constraint,
        )
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time,
            f"BELOW_MIN_QUANTITY:{alloc.quantity}:{alloc.binding_constraint}",
            session=sess,
        )
        return None

    open_count = await db.scalar(
        text("""SELECT count(*) FROM orb_positions
                WHERE session_id=:sid AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
        {"sid": session_id},
    )
    if int(open_count or 0) >= settings.ALTOGUARDA_ORB_MAX_OPEN_POSITIONS:
        logger.warning("signal_rejected symbol=%s reason=MAX_OPEN_POSITIONS open=%s", sym, open_count)
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, "MAX_OPEN_POSITIONS",
            session=sess,
        )
        return None

    notional = entry_limit * alloc.quantity
    buying_power = Decimal(str(account.buying_power or 0))
    if buying_power > 0 and notional > buying_power - _reserved_notional:
        logger.warning(
            "signal_rejected symbol=%s reason=INSUFFICIENT_BUYING_POWER notional=%s bp=%s reserved=%s",
            sym, notional, buying_power, _reserved_notional,
        )
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, "INSUFFICIENT_BUYING_POWER",
            session=sess,
        )
        return None

    planned_risk = (entry_limit - stop_ref) * alloc.quantity

    if settings.TRADING_MODE.value == "LIVE":
        import pytz

        from app.services.live_trading_guards import run_all_live_guards
        _now_et = __import__("datetime").datetime.now(pytz.timezone("America/New_York"))
        _live_rejection = run_all_live_guards(
            equity=account.equity,
            planned_notional=entry_limit * alloc.quantity,
            planned_risk=planned_risk,
            daytrades_last_5_days=getattr(account, "daytrade_count", 0),
            # The losing streak, not the "losses" total (which never resets).
            consecutive_losses=int(sess.session_stats.get("consecutive_losses", 0)),
            session_realized_pnl=sess.realized_pnl,
            now_et=_now_et,
        )
        if _live_rejection:
            await _persist_signal_rejection(
                session_id, candidate, trigger_price, trigger_time,
                f"LIVE_GUARD:{_live_rejection[:50]}",
                session=sess,
            )
            return None

    return alloc, planned_risk


async def _entry_definitively_rejected(
    position_id: str,
    sym: str,
    exc: Exception,
    executor: Executor,
    sess: ORBSessionState,
) -> bool:
    """Mark the position REJECTED when the broker refused the entry and no order exists.

    403/422 (buying power, PDT protection, invalid price) are final — leaving them in
    RECOVERING holds the reservation and planned risk for the rest of the session.
    Returns False (caller falls back to lost-ack recovery) when the outcome is ambiguous.
    """
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in (403, 422):
        return False
    try:
        if await executor.get_order_state(position_id) is not None:
            return False
    except Exception:
        return False
    reason = classify_broker_rejection(exc)
    body = exc.response.text[:200]
    if reason == REJECT_HALTED:
        mark_suspected_halt(sess, sym)
    async with _sessions.begin() as db:
        await db.execute(
            text("""UPDATE orb_positions SET state='REJECTED', closed_at=now()
                    WHERE id=:pid AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
            {"pid": position_id},
        )
        await db.execute(
            text("""UPDATE orb_reservations SET state='RELEASED', released_at=now()
                    WHERE position_id=:pid AND state!='RELEASED'"""),
            {"pid": position_id},
        )
    if position_id in sess.active_positions:
        sess.active_positions[position_id].transition(ORBPositionState.REJECTED)
    sess.session_stats["rejected"] = sess.session_stats.get("rejected", 0) + 1
    logger.error(
        "entry_rejected_by_broker symbol=%s status=%d reason=%s body=%s",
        sym, exc.response.status_code, reason, body,
    )
    return True


async def _submit_bracket_with_recovery(
    position_id: str,
    sym: str,
    actual_qty: int,
    submitted_limit: Decimal,
    order_type: str,
    stop_ref: Decimal,
    entry_limit: Decimal,
    is_retest: bool,
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """Submit the entry order with its OTO stop leg and record the leg ID.

    No take-profit leg (RULE_MANIFEST["exit_rule"] = stop_or_eod).

    On submission failure: marks the position RECOVERING and schedules
    reconcile_position to recover via the deterministic client_order_id.
    Does NOT discard sess.session_entries on failure — the order may have
    been accepted by the broker even if the HTTP acknowledgment was lost.
    """
    try:
        result = await executor.submit_entry(
            BuyIntent(
                symbol=sym,
                quantity=actual_qty,
                limit_price=submitted_limit,
                client_order_id=position_id,
                order_type=order_type,
                stop_price=stop_ref if stop_ref and stop_ref > 0 else None,
            )
        )
        _stop_bid = getattr(result, "stop_broker_id", "")
        # When an OTO order fills immediately (retest limit above ask), Alpaca's POST
        # response may omit the legs array. Fetch the full order to recover the stop leg
        # ID so the STOP command is inserted and reconcile skips re-placement.
        if stop_ref and stop_ref > 0 and not _stop_bid:
            try:
                _full = await executor.get_order_state_by_broker_id(result.broker_order_id)
                if _full:
                    _stop_bid = _full.stop_leg_id or _stop_bid
            except Exception as _leg_exc:
                logger.warning(
                    "bracket_leg_fetch_fallback sym=%s err=%s — will reconcile", sym, _leg_exc
                )
        await _record_bracket_submission(
            position_id=position_id,
            sym=sym,
            broker_order_id=result.broker_order_id,
            stop_broker_id=_stop_bid,
            stop_ref=stop_ref,
            qty=actual_qty,
            entry_limit=entry_limit,
            order_type=order_type,
            is_retest=is_retest,
            executor=executor,
            session=sess,
        )
    except Exception as exc:
        logger.error("order_submit_failed symbol=%s err=%s", sym, exc)
        if await _entry_definitively_rejected(position_id, sym, exc, executor, sess):
            return
        async with _sessions.begin() as db:
            await db.execute(
                text("UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid"),
                {"pid": position_id},
            )
        # Mirror the DB: the RECOVERING watchdog then releases an entry that never reached
        # the broker (or escalates a stuck filled one) instead of it holding a slot all day.
        pos = sess.active_positions.get(position_id)
        if pos is not None and not pos.is_terminal():
            pos.transition(ORBPositionState.RECOVERING)
        asyncio.create_task(
            reconcile_position(position_id, executor, session=sess),
            name=f"lost-ack-recover-{sym}",
        )


async def process_breakout_signal(  # noqa: C901 — refactor debt (split this function)
    session_id: str,
    candidate: dict[str, Any],
    trigger_price: Decimal,
    trigger_time: datetime,
    observed_at: datetime,
    account: AccountState,
    executor: Executor,
    session_close: datetime,
    finalized_at: datetime,
    session: ORBSessionState | None = None,
) -> None:
    """Evaluate a breakout signal and submit an entry order if eligible.
    F3: inserts in FK dependency order: signal → position → reservation → command.
    F8: reads live exposure from DB, not process-local dict.
    """
    sess = session if session is not None else _sess()

    sym = candidate["symbol"]

    if sym in sess.session_entries:
        return

    # Exclude symbols already held by unrelated (non-ORB) positions in the account.
    if not await _check_symbol_exclusion(sym, session_id, executor):
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, "UNRELATED_HOLDING_EXISTS",
            session=sess,
        )
        return

    # ── Eligibility and pricing preconditions (pure, no I/O) ─────────────────
    precondition_rejection = _check_entry_preconditions(
        candidate, trigger_price, observed_at, session_close, finalized_at, sess.rules
    )
    if precondition_rejection:
        if precondition_rejection == "NO_ENTRY_LIMIT":
            logger.warning(
                "signal_rejected symbol=%s reason=NO_ENTRY_LIMIT atr=%s or_high=%s"
                " (ATR too small for a tradable entry limit above OR high)",
                sym,
                candidate.get("atr14"),
                candidate.get("or_high"),
            )
        elif precondition_rejection == "PRICE_EXCEEDS_LIMIT":
            logger.info(
                "signal_rejected symbol=%s reason=%s trigger=%s limit=%s",
                sym,
                precondition_rejection,
                trigger_price,
                candidate.get("entry_limit"),
            )
        else:
            logger.info("signal_rejected symbol=%s reason=%s", sym, precondition_rejection)
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, precondition_rejection,
            session=sess,
        )
        return

    # VWAP gate removed — see _check_entry_preconditions docstring for math proof.

    # ── Daily session loss limit: realized + broker-reported unrealized ──────
    loss_rejection = _check_daily_loss_limit(session_pnl(sess))
    if loss_rejection:
        logger.info(
            "signal_rejected symbol=%s reason=%s realized=%s unrealized=%s",
            sym,
            loss_rejection,
            sess.realized_pnl,
            sess.unrealized_pnl,
        )
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, loss_rejection,
            session=sess,
        )
        return

    # ── Kill switch, halts, account restrictions, position cap ───────────────
    risk_rejection = await check_entry_allowed(sym, account, sess)
    if risk_rejection:
        logger.warning("signal_rejected symbol=%s reason=%s", sym, risk_rejection)
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, risk_rejection,
            session=sess,
        )
        return

    # entry_limit is validated non-None by _check_entry_preconditions above
    entry_limit: Decimal = candidate["entry_limit"]
    _is_etf_floor = candidate.get("is_etf_floor", False)

    # Fetch current quote — detect retest, validate data quality, classify order type.
    # Returns (is_retest, order_type, ask) or None if quote is invalid (rejected).
    _quote_result = await _fetch_and_classify_quote(
        sym=sym, entry_limit=entry_limit, is_etf_floor=_is_etf_floor,
        resolved_feed=sess.resolved_feed, executor=executor,
    )
    if _quote_result is None:
        await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, "INVALID_QUOTE", session=sess)
        return
    _is_retest_entry, _order_type, ask = _quote_result
    # Resolve the submitted price and the worst plausible fill BEFORE sizing: an ETF market
    # order can fill above entry_limit, and sizing/reserving at entry_limit would understate
    # both per-share risk and the capital used.
    _submitted_limit = _calculate_entry_limit(
        entry_limit=entry_limit,
        or_high=candidate["or_high"],
        is_etf_floor=_is_etf_floor,
        is_retest_entry=_is_retest_entry,
        ask=ask,
        sym=sym,
    )
    _worst_entry = max(
        _submitted_limit,
        _worst_entry_price(entry_limit, candidate["or_high"], bool(_is_etf_floor), ask),
    )

    # Use rearm attempt count so each retry gets a fresh DB slot.
    _attempt = sess.session_rearm_count.get(sym, 0)
    position_id = _position_id(session_id, sym, _attempt)
    stop_ref = candidate["stop_reference"]

    async with _sessions.begin() as db:
        # Serialize concurrent signals with per-session advisory lock
        # Blocking (bounded) wait: a busy lock means another signal is mid-allocation, and
        # dropping this one silently lost valid trades. lock_timeout bounds the wait.
        await db.execute(text("SET LOCAL lock_timeout = '10s'"))
        try:
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"orb-entry:{session_id}"},
            )
        except Exception as _lock_exc:
            logger.error("signal_lock_timeout symbol=%s err=%s — signal dropped", sym, _lock_exc)
            raise

        # Idempotency: reject if already in progress
        existing = await db.scalar(
            text("SELECT state FROM orb_positions WHERE id=:pid"),
            {"pid": position_id},
        )
        if existing:
            logger.info("signal_duplicate symbol=%s existing_state=%s", sym, existing)
            return

        # Checked as late as possible (after the quote fetch and the lock wait): an entry
        # whose unfilled-cancel cannot fire before the entry cutoff is not submitted.
        if entry_cutoff_too_close(datetime.now(UTC), session_close, sess.rules):
            logger.info("signal_rejected symbol=%s reason=ENTRY_CUTOFF_TOO_CLOSE", sym)
            await _persist_signal_rejection(
                session_id, candidate, trigger_price, trigger_time, "ENTRY_CUTOFF_TOO_CLOSE",
                session=sess,
            )
            return

        # F8: allocate position size + enforce live guards inside the advisory lock
        _alloc_result = await _compute_entry_allocation(
            db=db,
            session_id=session_id,
            sym=sym,
            entry_limit=_worst_entry,  # worst plausible fill, not the nominal limit
            stop_ref=stop_ref,
            candidate=candidate,
            account=account,
            trigger_price=trigger_price,
            trigger_time=trigger_time,
            sess=sess,
        )
        if _alloc_result is None:
            return
        alloc, planned_risk = _alloc_result

        # Post-allocation size modifiers (reduce-only; see compute_entry_size).
        _intel_tier_for_sym = sess.intel_tier.get(sym, "unranked")
        _gate_active = bool(
            sess.intel_consumer is not None
            and getattr(sess.intel_consumer, "gate_active", False)
        )
        _baseline_qty = int(alloc.quantity)
        try:
            _risk_budget: Decimal | None = orb_portfolio.RISK_PER_TRADE * Decimal(
                str(alloc.effective_equity)
            )
        except Exception:
            _risk_budget = None
        _pred_ret = sess.ranking_details.get(sym, {}).get("predicted_return_pct")
        _sizing = compute_entry_size(
            base_qty=_baseline_qty,
            base_planned_risk=planned_risk,
            risk_budget=_risk_budget,
            gate_active=_gate_active,
            intel_tier=_intel_tier_for_sym,
            spy_below_sma200=sess.spy_below_sma200,
            vix_stress=sess.vix_stress,
            agi_direction_multiplier=sess.agi_direction_multiplier,
            agi_tail_multiplier=sess.agi_tail_multiplier,
            predicted_return_pct=_pred_ret,
            intel_model_tier=sess.intel_model_tier,
            open_positions=len(sess.active_positions),
            max_open_positions=settings.ALTOGUARDA_ORB_MAX_OPEN_POSITIONS,
            disabled_levers=sess.agi_levers_disabled,
        )
        logger.info(
            "entry_sizing sym=%s baseline=%d final=%d tier=%s gate_active=%s "
            "regime_factor=%s spy_below_sma200=%s vix_stress=%s "
            "agi_direction=%.2f agi_tail=%.2f model_tier=%s pred_ret=%s "
            "pred_ret_counterfactual_qty=%s doubtful_counterfactual_qty=%s "
            "planned_risk=%s rejection=%s",
            sym, _baseline_qty, _sizing.quantity, _intel_tier_for_sym, _gate_active,
            _sizing.regime_factor, sess.spy_below_sma200, sess.vix_stress,
            sess.agi_direction_multiplier, sess.agi_tail_multiplier, sess.intel_model_tier,
            _pred_ret, _sizing.predicted_return_counterfactual_qty,
            _sizing.doubtful_counterfactual_qty, _sizing.planned_risk,
            _sizing.rejection_reason,
        )
        if _sizing.rejection_reason is not None:
            await _persist_signal_rejection(
                session_id, candidate, trigger_price, trigger_time, _sizing.rejection_reason,
                session=sess, lever_effects=[e.as_dict() for e in _sizing.lever_effects],
            )
            return
        _actual_qty = _sizing.quantity
        planned_risk = _sizing.planned_risk
        _shadow_qty = _sizing.doubtful_counterfactual_qty

        # F3: insert signal → position → reservation → command in FK dependency order
        await _insert_entry_to_db(
            db=db,
            session_id=session_id,
            position_id=position_id,
            sym=sym,
            candidate=candidate,
            trigger_price=trigger_price,
            trigger_time=trigger_time,
            entry_limit=_worst_entry,  # planned price + reservation = the sizing price
            stop_ref=stop_ref,
            planned_risk=planned_risk,
            actual_qty=_actual_qty,
            submitted_limit=_submitted_limit,
            is_retest=_is_retest_entry,
            session=sess,
        )
        # Compute sig_id for attribution (same deterministic hash as _insert_entry_to_db)
        sig_id = alt_orb.signal_id(
            trigger_time.date(), sym, trigger_time, candidate["or_high"], sess.resolved_feed
        )

    # ── Attribution persistence (after trading transaction commits) ────────────
    # Fires AFTER the advisory-lock context exits and the trading TX commits.
    # Uses a separate DB session — failure cannot affect already-committed trading records.
    # Records which intelligence tier this symbol was in at freeze time.
    _mode = getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled")
    if sess.intel_consumer and getattr(sess.intel_consumer, "enabled", False):
        _consumption = f"GATE_{_intel_tier_for_sym.upper()}"  # e.g. GATE_APPROVED, GATE_DOUBTFUL
    else:
        _consumption = "DISABLED"

    _attr_task = asyncio.create_task(
        _persist_attribution_safe(
            session_id=session_id,
            signal_id=sig_id,
            account_id=account.id or getattr(settings, "ALTOGUARDA_PAPER_ACCOUNT_ID", ""),
            symbol=sym,
            intelligence_tier=_intel_tier_for_sym,
            consumption_result=_consumption,
            baseline_quantity=_baseline_qty,
            actual_quantity=_actual_qty,
            candidate_snapshot_id=sess.cand_snap_id,
            candidate_content_digest=sess.cand_digest,
            shadow_quantity=_shadow_qty,
            lever_effects=[e.as_dict() for e in _sizing.lever_effects],
            session=sess,
        ),
        name=f"orb-attribution-{sig_id[:8]}",
    )
    sess.attribution_tasks.add(_attr_task)
    _attr_task.add_done_callback(sess.attribution_tasks.discard)

    # Mark symbol in-flight locally BEFORE broker POST
    sess.session_entries.add(sym)
    sess.session_stats["attempted"] = sess.session_stats.get("attempted", 0) + 1
    sess.active_positions[position_id] = ORBPosition(
        position_id=position_id,
        symbol=sym,
        state=ORBPositionState.SUBMITTED,
        session_id=session_id,
        is_etf_floor=_is_etf_floor,
    )

    # _submitted_limit was resolved before sizing (see above).

    # M5: For retest entries the ENTRY command was persisted with entry_limit (ask unknown at
    # DB-write time). Patch the payload now that _calculate_entry_limit resolved the actual
    # ask-adjusted limit — audit trail only, failure does not affect trading.
    # NOTE: never write ``:param::type`` in text() — SQLAlchemy's bind regex skips a name
    # followed by ':' so the literal ``:lp::text`` reached asyncpg (syntax error at ":").
    # Use CAST(:param AS type). Guarded by tests/test_sql_bind_casts.py.
    if _submitted_limit != entry_limit:
        try:
            async with _sessions.begin() as _upd_db:
                await _upd_db.execute(
                    text("""UPDATE orb_commands
                            SET payload = payload || jsonb_build_object('limit_price', CAST(:lp AS text))
                            WHERE id = :pid AND command_type = 'ENTRY'"""),
                    {"lp": str(_submitted_limit), "pid": position_id},
                )
        except Exception as _upd_exc:
            logger.warning(
                "entry_command_limit_update_failed symbol=%s err=%s — audit only, trading not affected",
                sym,
                _upd_exc,
            )

    # Last gate before the broker. The risk gate ran before several awaits (quote fetch,
    # allocation transaction); a kill switch, loss-limit flatten or entry-window close in
    # between must still stop this order — flatten cannot cancel an in-flight entry.
    _late_block = (
        ("WORKER_LOCK_LOST" if trading_fenced() else None)
        or sess.entries_halt_reason
        or entry_blocking_degraded_reason(sess, entering_position_id=position_id)
        or (None if sess.new_entries_open else "ENTRY_WINDOW_CLOSED")
    )
    if not _late_block:
        _ks = await read_kill_switch(max_age=0)
        if _ks.entries_halted or _ks.flatten_requested:
            _late_block = "KILL_SWITCH"
    if not _late_block and is_halted(sess, sym):
        _late_block = "SYMBOL_HALTED"
    if _late_block:
        await _abort_entry_before_submit(position_id, sym, _late_block, sess)
        return

    await _submit_bracket_with_recovery(
        position_id=position_id,
        sym=sym,
        actual_qty=_actual_qty,
        submitted_limit=_submitted_limit,
        order_type=_order_type,
        stop_ref=stop_ref,
        entry_limit=entry_limit,
        is_retest=_is_retest_entry,
        executor=executor,
        sess=sess,
    )


async def _abort_entry_before_submit(
    position_id: str, sym: str, reason: str, sess: ORBSessionState
) -> None:
    """Cancel an accepted-but-unsent entry (nothing reached the broker)."""
    logger.warning("entry_aborted_before_submit symbol=%s reason=%s", sym, reason)
    try:
        async with _sessions.begin() as db:
            await db.execute(
                text("""UPDATE orb_positions SET state='CANCELED', closed_at=now()
                        WHERE id=:pid AND state IN ('RESERVED','SUBMITTED')"""),
                {"pid": position_id},
            )
            await db.execute(
                text("""UPDATE orb_reservations SET state='RELEASED', released_at=now()
                        WHERE position_id=:pid AND state!='RELEASED'"""),
                {"pid": position_id},
            )
    except Exception as exc:  # EOD cancels leftover RESERVED rows
        logger.error("entry_abort_persist_failed symbol=%s err=%s", sym, exc)
    pos = sess.active_positions.get(position_id)
    if pos is not None:
        pos.transition(ORBPositionState.CANCELED)
    sess.session_entries.discard(sym)
    # Next attempt needs a fresh position id: this one now has a CANCELED row, and reusing
    # it would make every later signal a "duplicate" (symbol silently blacklisted).
    sess.session_rearm_count[sym] = sess.session_rearm_count.get(sym, 0) + 1
    sess.session_stats["aborted_before_submit"] = sess.session_stats.get("aborted_before_submit", 0) + 1


async def _poll_cancel_until_terminal(
    position_id: str,
    broker_order_id: str,
    sym: str,
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """Poll broker until the cancelled entry order reaches a terminal state.

    Handles 5 scenarios:
    - filled / partially_filled before cancel landed → route to handle_fill
    - canceled / expired / rejected with partial fill → route to handle_fill
    - canceled / expired / rejected with no fill → CANCELED in DB, release reservation,
      re-arm symbol for one retest entry if this is the first zero-fill cancel
    - still pending after 5 back-off attempts → leave as SUBMITTED for REST reconciliation
    """
    await asyncio.sleep(1)
    for attempt in range(5):
        try:
            os = await executor.get_order_state_by_broker_id(broker_order_id)
            if not os:
                await asyncio.sleep(2**attempt)
                continue
            status = os.status
            filled_qty_i = os.filled_qty
            avg_p = os.avg_price

            if status in ("filled", "partially_filled"):
                if filled_qty_i > 0 and avg_p:
                    await handle_fill(
                        {"order": {"id": broker_order_id}, "qty": str(filled_qty_i), "price": str(avg_p)},
                        executor,
                        session=sess,
                    )
                return

            if status in ORDER_DEAD_STATUSES:
                if filled_qty_i > 0 and avg_p:
                    # Partial fill before cancel landed — protect actual shares
                    await handle_fill(
                        {"order": {"id": broker_order_id}, "qty": str(filled_qty_i), "price": str(avg_p)},
                        executor,
                        session=sess,
                    )
                else:
                    # Fully canceled with no fill — release reservation
                    async with _sessions.begin() as db:
                        await db.execute(
                            # OTO entries are PROTECTED in the DB from submission,
                            # so match both states (zero shares only).
                            text("""UPDATE orb_positions
                                    SET state='CANCELED', closed_at=now()
                                    WHERE id=:pid AND state IN ('SUBMITTED','PROTECTED')
                                      AND coalesce(actual_quantity, 0) = 0"""),
                            {"pid": position_id},
                        )
                        await db.execute(
                            text("""UPDATE orb_reservations
                                    SET state='RELEASED', released_at=now()
                                    WHERE position_id=:pid"""),
                            {"pid": position_id},
                        )
                    _mem = sess.active_positions.get(position_id)
                    # The trade-update path may already have closed it (zero shares);
                    # re-arm either way so the outcome does not depend on who won the race.
                    if _mem is not None and not _mem.is_terminal():
                        _mem.transition(ORBPositionState.CANCELED)
                    logger.info(
                        "entry_canceled_confirmed symbol=%s broker_id=%s", sym, broker_order_id[:8]
                    )
                    # Re-arm: allow one retry if this was the first zero-fill cancel.
                    # A retest breakout is often stronger than the initial attempt.
                    sess.session_rearm_count[sym] = sess.session_rearm_count.get(sym, 0) + 1
                    if sess.session_rearm_count.get(sym, 0) < 2:
                        sess.session_entries.discard(sym)
                        logger.info(
                            "rearm_allowed symbol=%s attempt=%d — re-armed for retest entry",
                            sym,
                            sess.session_rearm_count[sym],
                        )
                    else:
                        logger.info("rearm_blacklisted symbol=%s — max 2 attempts reached", sym)
                return

            await asyncio.sleep(2**attempt)

        except Exception as exc:
            logger.warning("cancel_confirm_failed attempt=%d symbol=%s err=%s", attempt, sym, exc)
            await asyncio.sleep(2**attempt)

    logger.warning(
        "cancel_unconfirmed symbol=%s — state left as SUBMITTED for REST reconciliation", sym
    )


async def _cancel_if_unfilled(
    position_id: str,
    broker_order_id: str,
    sym: str,
    executor: Executor,
    ttl: int | None = None,
    session: ORBSessionState | None = None,
) -> None:
    """Cancel an unfilled entry order after `ttl` seconds.

    ttl defaults to entry_ttl_seconds (60s) for initial breakout entries.
    Retest entries (price already above OR_high at submission) use
    entry_retest_ttl_seconds (600s = 10min) so the stock has time to
    pull back to the OR_high support level before giving up.

    The TTL is capped so the cancel fires no later than the entry cutoff (early-close
    aware, via sess.session_close): an entry must not rest and fill after the cutoff.
    Every scheduling path (submission, restart re-arm, adopted lost-ack) goes through here.

    A cancel request is not confirmation — delegates to _poll_cancel_until_terminal
    to handle fill/partial-fill/canceled/still-pending scenarios.
    """
    sess = session if session is not None else _sess()
    if ttl is None:
        ttl = int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
    capped = effective_entry_ttl(ttl, datetime.now(UTC), sess.session_close, sess.rules)
    if capped < ttl:
        logger.info(
            "entry_ttl_capped_at_cutoff symbol=%s ttl=%ds capped=%ds", sym, ttl, capped
        )
    await asyncio.sleep(capped)
    pos = sess.active_positions.get(position_id)
    if pos is None:
        return

    # Normal path: entry is still SUBMITTED after TTL
    if pos.state == ORBPositionState.SUBMITTED:
        pass  # fall through to cancel logic below
    elif pos.state == ORBPositionState.PROTECTED and (pos.actual_quantity or 0) == 0:
        # Bracket OCA entry that never filled: DB set state=PROTECTED at bracket submission
        # but actual_quantity is 0. Cancel the OCA entry — Alpaca auto-cancels stop+target
        # legs. Reconcile then closes the position and releases the reservation.
        logger.info(
            "bracket_entry_unfilled_ttl symbol=%s — cancelling OCA entry order (no fill)", sym
        )
    else:
        return

    try:
        cancelled = await executor.cancel_order(broker_order_id)
        if not cancelled:
            logger.warning(
                "cancel_order_failed symbol=%s broker_id=%s — may already be terminal",
                sym,
                broker_order_id[:8],
            )
    except Exception as exc:
        # Still confirm below: the order may be terminal anyway, and if it is still working
        # the periodic stale-entry sweep re-issues the cancel.
        logger.warning("cancel_request_failed symbol=%s err=%s", sym, exc)

    await _poll_cancel_until_terminal(position_id, broker_order_id, sym, executor, sess)


STALE_ENTRY_GRACE_SECONDS = 60


async def cancel_stale_entries(executor: Executor, session: ORBSessionState | None = None) -> None:
    """Backstop for the TTL timer: cancel any zero-fill entry still working past the
    longest TTL. A lost cancel, a crashed timer task or a missed 'canceled' event must not
    leave a stale limit working for the rest of the day (or close a dead row late)."""
    sess = session if session is not None else _sess()
    if not sess.session_id:
        return
    max_age = int(alt_orb.RULE_MANIFEST["entry_retest_ttl_seconds"][0]) + STALE_ENTRY_GRACE_SECONDS
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""SELECT id, symbol, broker_order_id FROM orb_positions
                            WHERE session_id=:sid
                              AND state IN ('SUBMITTED','PROTECTED')
                              AND coalesce(actual_quantity, 0) = 0
                              AND broker_order_id IS NOT NULL
                              AND submitted_at < now() - make_interval(secs => :age)"""),
                    {"sid": sess.session_id, "age": max_age},
                )
            )
            .mappings()
            .all()
        )
    for r in rows:
        pid, sym, oid = str(r["id"]), str(r["symbol"]), str(r["broker_order_id"])
        try:
            os = await executor.get_order_state_by_broker_id(oid)
        except Exception as exc:
            logger.warning("stale_entry_lookup_failed symbol=%s err=%s", sym, exc)
            continue
        if os is None or os.filled_qty > 0:
            continue  # unknown, or has shares: reconcile_position owns it
        if os.status in ORDER_DEAD_STATUSES:
            await _poll_cancel_until_terminal(pid, oid, sym, executor, sess)  # closes the row
            continue
        if os.status in ORDER_WORKING_STATUSES:
            logger.error("stale_entry_working symbol=%s broker_id=%s status=%s — cancelling",
                         sym, oid[:8], os.status)
            try:
                await executor.cancel_order(oid)
            except Exception as exc:
                logger.warning("stale_entry_cancel_failed symbol=%s err=%s", sym, exc)
                continue
            await _poll_cancel_until_terminal(pid, oid, sym, executor, sess)
