"""ORB entry execution engine — breakout handler, signal processing, and order submission.

Orchestrates the full entry flow: on_breakout_handler → _confirm_and_enter →
process_breakout_signal. Validation and DB persistence are delegated to
orb_signal and orb_persist_entry respectively.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal, localcontext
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
from app.orb_risk import check_entry_allowed, is_halted, mark_suspected_halt, session_pnl
from app.orb_signal import (
    _calculate_bracket_pricing,
    _check_daily_loss_limit,
    _check_entry_preconditions,
    _check_symbol_exclusion,
    _fetch_and_classify_quote,
    _latest_trade_price,
    _query_live_exposure,
)
from app.orb_universe import is_sector_allowed
from app.orb_utilities import (
    ORDER_DEAD_STATUSES,
    REJECT_HALTED,
    _position_id,
    classify_broker_rejection,
)
from app.research import alt_orb, orb_portfolio

logger = __import__("structlog").get_logger(__name__)
_logger = logger

_MIN_QUANTITY = 5  # Minimum economically meaningful position size (shares)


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
            session_id, candidate, trigger_price, trigger_time, "LAST_TRADE_UNAVAILABLE"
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
            session_id, candidate, trigger_price, trigger_time, "CANDLE_CLOSE_REJECTED"
        )
        return

    spy_prior = sess.spy_prior_close
    if spy_prior is not None and spy_prior > 0:
        is_weak = await _check_relative_strength(
            sym, candidate, latest_price, spy_prior, sess.resolved_feed, executor
        )
        if is_weak:
            await _persist_signal_rejection(
                session_id, candidate, trigger_price, trigger_time, "RELATIVE_WEAKNESS"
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

    # M7: Broker cash doesn't reflect RESERVED positions (no order placed at broker yet).
    # Deduct their notional so q_cash doesn't over-allocate when RESERVED slots are queued.
    _reserved_rows = (
        (
            await db.execute(
                text("""SELECT planned_entry_price, planned_quantity
                        FROM orb_positions
                        WHERE session_id=:sid AND state='RESERVED'"""),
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
            session_id, candidate, trigger_price, trigger_time, "MAX_OPEN_POSITIONS"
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
            session_id, candidate, trigger_price, trigger_time, "INSUFFICIENT_BUYING_POWER"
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
            consecutive_losses=sess.session_stats.get("stopped", 0),
            session_realized_pnl=sess.realized_pnl,
            now_et=_now_et,
        )
        if _live_rejection:
            await _persist_signal_rejection(
                session_id, candidate, trigger_price, trigger_time,
                f"LIVE_GUARD:{_live_rejection[:50]}",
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
    target_price: Decimal | None,
    entry_limit: Decimal,
    is_retest: bool,
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """Submit the bracket entry order and record its broker leg IDs.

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
                take_profit_price=target_price,
            )
        )
        _stop_bid = getattr(result, "stop_broker_id", "")
        _target_bid = getattr(result, "target_broker_id", "")
        # When a bracket order fills immediately (retest limit above ask), Alpaca's POST
        # response omits the legs array. Fetch the full order to recover the child IDs so
        # the STOP/TARGET commands are inserted and reconcile skips re-placement.
        if target_price and stop_ref and not (_stop_bid and _target_bid):
            try:
                _full = await executor.get_order_state_by_broker_id(result.broker_order_id)
                if _full:
                    _stop_bid = _full.stop_leg_id or _stop_bid
                    _target_bid = _full.target_leg_id or _target_bid
            except Exception as _leg_exc:
                logger.warning(
                    "bracket_leg_fetch_fallback sym=%s err=%s — will reconcile", sym, _leg_exc
                )
        await _record_bracket_submission(
            position_id=position_id,
            sym=sym,
            broker_order_id=result.broker_order_id,
            stop_broker_id=_stop_bid,
            target_broker_id=_target_bid,
            stop_ref=stop_ref,
            target_price=target_price,
            qty=actual_qty,
            entry_limit=entry_limit,
            order_type=order_type,
            is_retest=is_retest,
            executor=executor,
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
        asyncio.create_task(
            reconcile_position(position_id, executor, session=sess),
            name=f"lost-ack-recover-{sym}",
        )


async def process_breakout_signal(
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
            session_id, candidate, trigger_price, trigger_time, "UNRELATED_HOLDING_EXISTS"
        )
        return

    # ── Eligibility and pricing preconditions (pure, no I/O) ─────────────────
    precondition_rejection = _check_entry_preconditions(
        candidate, trigger_price, observed_at, session_close, finalized_at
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
            session_id, candidate, trigger_price, trigger_time, precondition_rejection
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
            session_id, candidate, trigger_price, trigger_time, loss_rejection
        )
        return

    # ── Kill switch, halts, account restrictions, position cap ───────────────
    risk_rejection = await check_entry_allowed(sym, account, sess)
    if risk_rejection:
        logger.warning("signal_rejected symbol=%s reason=%s", sym, risk_rejection)
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, risk_rejection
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
        await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, "INVALID_QUOTE")
        return
    _is_retest_entry, _order_type, ask = _quote_result
    _submitted_limit = entry_limit

    # Use rearm attempt count so each retry gets a fresh DB slot.
    _attempt = sess.session_rearm_count.get(sym, 0)
    position_id = _position_id(session_id, sym, _attempt)
    stop_ref = candidate["stop_reference"]

    async with _sessions.begin() as db:
        # Serialize concurrent signals with per-session advisory lock
        locked = await db.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
            {"key": f"orb-entry:{session_id}"},
        )
        if not locked:
            logger.warning("signal_lock_contention symbol=%s", sym)
            return

        # Idempotency: reject if already in progress
        existing = await db.scalar(
            text("SELECT state FROM orb_positions WHERE id=:pid"),
            {"pid": position_id},
        )
        if existing:
            logger.info("signal_duplicate symbol=%s existing_state=%s", sym, existing)
            return

        # F8: allocate position size + enforce live guards inside the advisory lock
        _alloc_result = await _compute_entry_allocation(
            db=db,
            session_id=session_id,
            sym=sym,
            entry_limit=entry_limit,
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

        # Apply intelligence tier as a position size modifier.
        # doubtful → 50% of allocated size; approved/unranked → full size.
        # The hard entry block was removed: a confirmed price breakout with high RVOL
        # is the market's vote — intel tier informs sizing, not whether to trade at all.
        _intel_tier_for_sym = sess.intel_tier.get(sym, "unranked")
        _gate_active = (
            sess.intel_consumer is not None
            and getattr(sess.intel_consumer, "gate_active", False)
        )
        _baseline_qty = int(alloc.quantity)
        if _gate_active and _intel_tier_for_sym == "doubtful":
            _actual_qty = max(0, _baseline_qty // 2)
            planned_risk = planned_risk / 2
            logger.info(
                "intel_tier sym=%s tier=doubtful mode=%s — size_reduced baseline=%d actual=%d",
                sym,
                getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled"),
                _baseline_qty,
                _actual_qty,
            )
            if _actual_qty < _MIN_QUANTITY:
                logger.info(
                    "signal_rejected symbol=%s reason=BELOW_MIN_QUANTITY_AFTER_INTEL "
                    "qty=%d tier=doubtful",
                    sym, _actual_qty,
                )
                await _persist_signal_rejection(
                    session_id, candidate, trigger_price, trigger_time,
                    f"BELOW_MIN_QUANTITY_AFTER_INTEL:{_actual_qty}",
                )
                return
        else:
            _actual_qty = _baseline_qty
            if sess.intel_consumer and getattr(sess.intel_consumer, "enabled", False):
                logger.info(
                    "intel_tier sym=%s tier=%s mode=%s — baseline_qty=%d",
                    sym,
                    _intel_tier_for_sym,
                    getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled"),
                    _actual_qty,
                )

        # Bear-regime size reduction: SPY below 200-day SMA halves position size.
        # ORB breakout reliability drops in bear regimes — fewer buyers to sustain moves.
        if sess.spy_below_sma200:
            _pre_regime_qty = _actual_qty
            _actual_qty = max(0, _actual_qty // 2)
            planned_risk = planned_risk * _actual_qty / _pre_regime_qty if _pre_regime_qty else planned_risk
            logger.info(
                "bear_regime_size_reduced sym=%s pre=%d post=%d spy_below_sma200=True",
                sym, _pre_regime_qty, _actual_qty,
            )
            if _actual_qty < _MIN_QUANTITY:
                logger.info(
                    "signal_rejected symbol=%s reason=BELOW_MIN_QUANTITY_BEAR_REGIME qty=%d",
                    sym, _actual_qty,
                )
                await _persist_signal_rejection(
                    session_id, candidate, trigger_price, trigger_time,
                    f"BELOW_MIN_QUANTITY_BEAR_REGIME:{_actual_qty}",
                )
                return

        # VIX stress size reduction: VIX > 30 halves position size.
        # Elevated implied vol means wider intraday swings — stops get hit more often
        # and breakout follow-through is unreliable.
        if sess.vix_stress and _actual_qty > 0:
            _pre_vix_qty = _actual_qty
            _actual_qty = max(0, _actual_qty // 2)
            planned_risk = planned_risk * _actual_qty / _pre_vix_qty if _pre_vix_qty else planned_risk
            logger.info(
                "vix_stress_size_reduced sym=%s pre=%d post=%d",
                sym, _pre_vix_qty, _actual_qty,
            )
            if _actual_qty < _MIN_QUANTITY:
                logger.info(
                    "signal_rejected symbol=%s reason=BELOW_MIN_QUANTITY_VIX_STRESS qty=%d",
                    sym, _actual_qty,
                )
                await _persist_signal_rejection(
                    session_id, candidate, trigger_price, trigger_time,
                    f"BELOW_MIN_QUANTITY_VIX_STRESS:{_actual_qty}",
                )
                return

        # MarketRegimeAssessment multiplier (from alt-agi, fetched at 8:55 AM).
        # Applies AFTER local regime checks (SPY SMA200, VIX) so they stack.
        if sess.regime_multiplier < 1.0 and _actual_qty > 0:
            _pre_regime_qty = _actual_qty
            _actual_qty = max(0, int(_actual_qty * sess.regime_multiplier))
            planned_risk = planned_risk * _actual_qty / _pre_regime_qty if _pre_regime_qty else planned_risk
            logger.info(
                "regime_multiplier_applied sym=%s pre=%d post=%d multiplier=%.2f",
                sym, _pre_regime_qty, _actual_qty, sess.regime_multiplier,
            )
            if _actual_qty < _MIN_QUANTITY:
                await _persist_signal_rejection(
                    session_id, candidate, trigger_price, trigger_time,
                    f"BELOW_MIN_QUANTITY_REGIME:{_actual_qty}",
                )
                return

        # predicted_return_pct: continuous scale within approved tier (±20%).
        _rd = sess.ranking_details.get(sym, {})
        _pred_ret = _rd.get("predicted_return_pct")
        if _pred_ret is not None and _intel_tier_for_sym == "approved" and _actual_qty > 0:
            _scale = min(1.2, max(0.8, _pred_ret / 1.5))
            _pre_pred_qty = _actual_qty
            _actual_qty = max(0, int(_actual_qty * _scale))
            planned_risk = planned_risk * _actual_qty / _pre_pred_qty if _pre_pred_qty else planned_risk
            if _actual_qty != _pre_pred_qty:
                logger.info(
                    "predicted_return_scaled sym=%s pred=%.2f scale=%.2f pre=%d post=%d",
                    sym, _pred_ret, _scale, _pre_pred_qty, _actual_qty,
                )

        # model_id: when only deterministic (no Hermes), apply 15% haircut if heavily deployed.
        if (
            sess.intel_model_tier == "deterministic"
            and _actual_qty > 0
            and len(sess.active_positions) >= settings.ALTOGUARDA_ORB_MAX_OPEN_POSITIONS * 0.6
        ):
            _pre_model_qty = _actual_qty
            _actual_qty = max(0, int(_actual_qty * 0.85))
            planned_risk = planned_risk * _actual_qty / _pre_model_qty if _pre_model_qty else planned_risk
            logger.info(
                "deterministic_haircut sym=%s pre=%d post=%d tier=%s open_positions=%d",
                sym, _pre_model_qty, _actual_qty, sess.intel_model_tier,
                len(sess.active_positions),
            )

        if _actual_qty < _MIN_QUANTITY:
            await _persist_signal_rejection(
                session_id, candidate, trigger_price, trigger_time,
                f"BELOW_MIN_QUANTITY_FINAL:{_actual_qty}",
            )
            return

        # F3: insert signal → position → reservation → command in FK dependency order
        await _insert_entry_to_db(
            db=db,
            session_id=session_id,
            position_id=position_id,
            sym=sym,
            candidate=candidate,
            trigger_price=trigger_price,
            trigger_time=trigger_time,
            entry_limit=entry_limit,
            stop_ref=stop_ref,
            planned_risk=planned_risk,
            actual_qty=_actual_qty,
            submitted_limit=_submitted_limit,
            is_retest=_is_retest_entry,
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

    # Refine submitted price and compute bracket targets.
    _submitted_limit, _target_price = _calculate_bracket_pricing(
        entry_limit=entry_limit,
        stop_ref=stop_ref,
        or_high=candidate["or_high"],
        is_etf_floor=_is_etf_floor,
        is_retest_entry=_is_retest_entry,
        ask=ask,
        sym=sym,
    )

    # M5: For retest entries the ENTRY command was persisted with entry_limit (ask unknown at
    # DB-write time). Patch the payload now that _calculate_bracket_pricing resolved the actual
    # ask-adjusted limit — audit trail only, failure does not affect trading.
    if _submitted_limit != entry_limit:
        try:
            async with _sessions.begin() as _upd_db:
                await _upd_db.execute(
                    text("""UPDATE orb_commands
                            SET payload = payload || jsonb_build_object('limit_price', :lp::text)
                            WHERE id = :pid AND command_type = 'ENTRY'"""),
                    {"lp": str(_submitted_limit), "pid": position_id},
                )
        except Exception as _upd_exc:
            logger.warning(
                "entry_command_limit_update_failed symbol=%s err=%s — audit only, trading not affected",
                sym,
                _upd_exc,
            )

    await _submit_bracket_with_recovery(
        position_id=position_id,
        sym=sym,
        actual_qty=_actual_qty,
        submitted_limit=_submitted_limit,
        order_type=_order_type,
        stop_ref=stop_ref,
        target_price=_target_price,
        entry_limit=entry_limit,
        is_retest=_is_retest_entry,
        executor=executor,
        sess=sess,
    )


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
                            text("""UPDATE orb_positions
                                    SET state='CANCELED', closed_at=now()
                                    WHERE id=:pid AND state='SUBMITTED'"""),
                            {"pid": position_id},
                        )
                        await db.execute(
                            text("""UPDATE orb_reservations
                                    SET state='RELEASED', released_at=now()
                                    WHERE position_id=:pid"""),
                            {"pid": position_id},
                        )
                    if position_id in sess.active_positions:
                        sess.active_positions[position_id].transition(ORBPositionState.CANCELED)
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

    A cancel request is not confirmation — delegates to _poll_cancel_until_terminal
    to handle fill/partial-fill/canceled/still-pending scenarios.
    """
    sess = session if session is not None else _sess()
    if ttl is None:
        ttl = int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
    await asyncio.sleep(ttl)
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
        try:
            await executor.cancel_order(broker_order_id)
        except Exception as exc:
            logger.warning("bracket_ttl_cancel_failed symbol=%s err=%s", sym, exc)
        return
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
        logger.warning("cancel_request_failed symbol=%s err=%s", sym, exc)
        return

    await _poll_cancel_until_terminal(position_id, broker_order_id, sym, executor, sess)
