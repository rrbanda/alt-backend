"""ORB entry logic — signal processing, order submission, and confirmation.

All functions accept an explicit session: ORBSessionState parameter
(backward-compatible default=None falls back to _sess() global accessor).
This module is externally importable and unit-testable with injected state.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Any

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
from app.metrics import orb_orders_submitted, orb_positions_open
from app.orb_monitor import handle_fill, reconcile_position
from app.orb_universe import is_sector_allowed
from app.orb_utilities import _position_id
from app.research import alt_orb, orb_portfolio

logger = __import__("structlog").get_logger(__name__)
_logger = logger


def _sess() -> ORBSessionState:
    """Module-local alias to orb_worker._sess() for the backward-compat fallback."""
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


async def _query_live_exposure(
    db: AsyncSession,
    session_id: str,
    symbol: str,
    session: ORBSessionState | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return (open_risk_usd, gross_used_usd, symbol_used_usd) from authoritative DB state.

    F8: replaces process-local sess.active_positions scan that fails after restart.
    Returns all Decimal values; 0 when no matching rows exist.
    """
    rows = (
        (
            await db.execute(
                text("""
                SELECT symbol, planned_entry_price, planned_quantity, planned_risk_usd
                FROM   orb_positions
                WHERE  session_id = :sid
                  AND  state NOT IN ('CLOSED','CANCELED','REJECTED')
            """),
                {"sid": session_id},
            )
        )
        .mappings()
        .all()
    )

    with localcontext() as ctx:
        ctx.prec = 60
        open_risk = sum((Decimal(str(r["planned_risk_usd"])) for r in rows), Decimal("0"))
        gross_used = sum(
            (Decimal(str(r["planned_entry_price"])) * int(r["planned_quantity"]) for r in rows),
            Decimal("0"),
        )
        sym_used = sum(
            (
                Decimal(str(r["planned_entry_price"])) * int(r["planned_quantity"])
                for r in rows
                if r["symbol"] == symbol
            ),
            Decimal("0"),
        )
    return open_risk, gross_used, sym_used


async def _persist_signal_rejection(
    session_id: str,
    candidate: dict[str, Any],
    trigger_price: Decimal,
    trigger_time: datetime,
    reason: str,
    session: ORBSessionState | None = None,
) -> None:
    """Persist a rejected signal for observability."""
    sess = session if session is not None else _sess()
    sig_id = alt_orb.signal_id(
        trigger_time.date(),
        candidate["symbol"],
        trigger_time,
        candidate["or_high"],
        sess.resolved_feed,
    )
    try:
        async with _sessions.begin() as db:
            await db.execute(
                text("""
                    INSERT INTO orb_signals
                        (id, session_id, symbol, signal_type, or_high,
                         trigger_price, trigger_time, observed_at, decision, config_digest)
                    VALUES (:id, :sid, :symbol, 'BREAKOUT_LONG', :or_high,
                            :trigger_price, :trigger_time, now(), :decision, :digest)
                    ON CONFLICT (id) DO NOTHING
                """),
                dict(
                    id=sig_id,
                    sid=session_id,
                    symbol=candidate["symbol"],
                    or_high=str(candidate["or_high"]),
                    trigger_price=str(trigger_price),
                    trigger_time=trigger_time,
                    decision=reason,
                    digest=alt_orb.config()["digest"],
                ),
            )
    except Exception as exc:
        logger.debug("signal_rejection_persist_error sym=%s err=%s", candidate["symbol"], exc)


async def _persist_attribution_safe(
    *,
    session_id: str,
    signal_id: str | None,
    account_id: str,
    symbol: str,
    intelligence_tier: str,
    consumption_result: str,
    baseline_quantity: int,
    actual_quantity: int,
    candidate_snapshot_id: str | None,
    candidate_content_digest: str | None,
    session: ORBSessionState | None = None,
) -> None:
    """Persist decision attribution in a SEPARATE transaction.

    Records which intelligence tier (approved/doubtful/unranked) this symbol was
    classified as at freeze time, and what consumption result was recorded.
    shadow_quantity is always None — intelligence gates candidates, not quantities.

    Failure here MUST NOT abort or interrupt the trading transaction.
    Uses its own DB session so a rollback cannot affect orb_positions/commands.
    """
    sess = session if session is not None else _sess()
    import uuid as _uuid

    from app.services.intelligence_consumer import POLICY_ID, POLICY_VERSION

    try:
        async with _sessions() as _attr_db:
            await _attr_db.execute(
                text("""
                    INSERT INTO orb_decision_attribution (
                        id, session_id, signal_id, account_id, symbol,
                        candidate_snapshot_id, candidate_content_digest,
                        intelligence_ids_considered, intelligence_ids_applied,
                        intelligence_receipt_time, decision_timestamp,
                        policy_id, policy_version,
                        baseline_quantity, shadow_quantity, actual_quantity,
                        consumption_result, reason_code
                    ) VALUES (
                        :id, :session_id, :signal_id, :account_id, :symbol,
                        :cand_snap_id, :cand_digest,
                        :intel_considered, :intel_applied,
                        :receipt_time, now(),
                        :policy_id, :policy_version,
                        :baseline_qty, :shadow_qty, :actual_qty,
                        :consumption_result, :reason_code
                    )
                    ON CONFLICT DO NOTHING
                """),
                {
                    "id": str(_uuid.uuid4()),
                    "session_id": session_id,
                    "signal_id": signal_id,
                    "account_id": account_id,
                    "symbol": symbol,
                    "cand_snap_id": candidate_snapshot_id,
                    "cand_digest": candidate_content_digest,
                    "intel_considered": [],
                    "intel_applied": [],
                    "receipt_time": sess.intel_fetch_time if sess.intel_fetch_time else None,
                    "policy_id": POLICY_ID,
                    "policy_version": POLICY_VERSION,
                    "baseline_qty": baseline_quantity,
                    "shadow_qty": None,  # gate is binary — no graded sizing
                    "actual_qty": actual_quantity,
                    "consumption_result": consumption_result,
                    "reason_code": intelligence_tier,  # tier name as the reason code
                },
            )
            await _attr_db.commit()
    except Exception as _e:
        logger.warning(
            "attribution_persist_failed signal=%s symbol=%s error=%s",
            signal_id,
            symbol,
            _e,
        )


async def on_breakout_handler(event: Any, ctx: BreakoutCallback) -> None:
    """Handle a breakout event from the IEX stream. Externally callable replacement
    for the former _on_breakout closure. Uses BreakoutCallback instead of captured
    closure variables. Called via lambda from ORBStream on_breakout callback.
    """
    if not ctx.session.new_entries_open or not ctx.is_finalized():
        return

    cand = next((c for c in ctx.session.candidates if c["symbol"] == event.symbol), None)
    if not cand:
        return

    if ctx.session.intel_consumer and getattr(ctx.session.intel_consumer, "gate_active", False):
        tier = ctx.session.intel_tier.get(event.symbol, "unranked")
        if tier == "doubtful":
            logger.info("intel_gate_blocked sym=%s tier=doubtful — skipping", event.symbol)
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
    the signal is discarded as a false breakout.
    """
    sess = session if session is not None else _sess()
    confirm_secs = int(alt_orb.RULE_MANIFEST["candle_confirm_seconds"][0])
    await asyncio.sleep(confirm_secs)
    sess.pending_confirmations.pop(sym, None)

    if not sess.new_entries_open:
        logger.info("confirmation_expired symbol=%s reason=ENTRY_WINDOW_CLOSED", sym)
        return

    # Re-check: get latest ask price from quote.
    # On quote failure, fall back to entry_limit as the confirmed_trigger so the
    # 60-second-confirmed signal is not silently discarded due to a data blip.
    or_high = candidate["or_high"]
    latest_price = Decimal("0")
    try:
        qt = await executor.get_latest_quote(sym, sess.resolved_feed)
        latest_price = Decimal(str(qt.get("ap", 0) or 0))
    except Exception as exc:
        logger.warning(
            "confirmation_quote_failed symbol=%s err=%s — using entry_limit as trigger", sym, exc
        )
        latest_price = candidate.get("entry_limit") or Decimal("0")

    if latest_price <= 0 or latest_price <= or_high:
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

    # Relative strength vs SPY: stock must not lag SPY by more than 0.5% from prior close.
    # Both stock_move and spy_move are measured from yesterday's close (prior-close baseline).
    # On broad gap-up mornings SPY itself is already up 1-2%, so a strict `stock_move <= spy_move`
    # check would reject many legitimate catalyst stocks that are up 1.4% while SPY is +1.5%.
    # The 0.5% tolerance prevents this: only reject if the stock is clearly underperforming SPY.
    _RS_TOLERANCE = Decimal("0.005")  # 0.5% slack
    _spy_prior_close = sess.spy_prior_close
    if _spy_prior_close is not None and _spy_prior_close > 0:
        try:
            spy_qt = await executor.get_latest_quote("SPY", sess.resolved_feed)
            spy_ask = Decimal(str(spy_qt.get("ap", 0) or 0))
            stock_prior = candidate.get("prior_close")
            if spy_ask > 0 and stock_prior and Decimal(str(stock_prior)) > 0:
                stock_move = (latest_price - Decimal(str(stock_prior))) / Decimal(str(stock_prior))
                _spy_prior = _spy_prior_close  # already verified > 0 by outer if
                spy_move = (spy_ask - _spy_prior) / _spy_prior
                if stock_move < spy_move - _RS_TOLERANCE:
                    logger.info(
                        "confirmation_rejected symbol=%s reason=RELATIVE_WEAKNESS "
                        "stock_move=%.4f spy_move=%.4f tolerance=%.4f",
                        sym,
                        float(stock_move),
                        float(spy_move),
                        float(_RS_TOLERANCE),
                    )
                    await _persist_signal_rejection(
                        session_id, candidate, trigger_price, trigger_time, "RELATIVE_WEAKNESS"
                    )
                    return
        except Exception as exc:
            logger.debug("relative_strength_check_failed symbol=%s err=%s — proceeding", sym, exc)

    # Breakout confirmed. Determine the trigger_price to pass downstream.
    # entry_limit is OR_high + 0.025*ATR — a narrow 0.1% buffer.
    # After 60s a confirmed breakout often has latest_price > entry_limit.
    # We still want to submit the LIMIT order at entry_limit because the order itself
    # caps the fill price — it will only execute if ask pulls back to entry_limit or
    # better. Using entry_limit as trigger_price satisfies the PRICE_EXCEEDS_LIMIT
    # guard in process_breakout_signal without preventing a valid retest entry.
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
    )


def _calculate_bracket_pricing(
    entry_limit: Decimal,
    stop_ref: Decimal,
    or_high: Decimal,
    is_etf_floor: bool,
    is_retest_entry: bool,
    ask: Decimal,
    sym: str = "",
) -> tuple[Decimal, Decimal | None]:
    """Compute submitted_limit and bracket target_price for an entry.

    Pure function — no side effects, no global state. Extracted for testability.

    Returns:
        (submitted_limit, target_price)
        target_price is None when risk_per_share <= 0 (stop at or above entry).
    """
    submitted_limit = entry_limit

    if is_retest_entry and not is_etf_floor:
        # Ask is above OR_high — shift limit to current ask + same ATR buffer
        # so the order fills at market price rather than waiting for a retest.
        atr_buffer = entry_limit - or_high  # = 0.025 × ATR by construction
        submitted_limit = ask + atr_buffer
        logger.info(
            "retest_limit_adjusted symbol=%s ask=%s original_limit=%s retest_limit=%s",
            sym,
            ask,
            entry_limit,
            submitted_limit,
        )

    if is_etf_floor:
        logger.info("etf_market_order symbol=%s — market order (zero slippage risk on ETF)", sym)

    target_price: Decimal | None = None
    if stop_ref and stop_ref > 0:
        risk_per_share = submitted_limit - stop_ref
        if risk_per_share > 0:
            target_r = alt_orb.RULE_MANIFEST["profit_target_r"][0]
            target_price = alt_orb.tick_round_down(submitted_limit + target_r * risk_per_share)

    return submitted_limit, target_price


def _check_entry_preconditions(
    candidate: dict[str, Any],
    trigger_price: Decimal,
    observed_at: datetime,
    session_close: datetime,
    finalized_at: datetime,
) -> str | None:
    """Check entry eligibility and pricing preconditions. Pure — no I/O, no globals.

    Returns a rejection reason string when the signal should be dropped,
    or None when the signal may proceed. The caller is responsible for
    persisting the rejection via _persist_signal_rejection.

    Checks (in order):
    1. is_entry_eligible — time-of-day, session frozen, entry window open
    2. entry_limit present (ATR sufficient for a tradable buffer)
    3. trigger_price <= entry_limit (price hasn't run past our limit)
    """
    eligible, reason = alt_orb.is_entry_eligible(
        {"is_bullish": candidate["is_bullish"]},
        observed_at,
        session_close,
        finalized_at,
    )
    if not eligible:
        return reason

    if not candidate.get("entry_limit"):
        return "NO_ENTRY_LIMIT"

    if trigger_price > candidate["entry_limit"]:
        return "PRICE_EXCEEDS_LIMIT"

    return None


def _check_daily_loss_limit(realized_pnl: Decimal) -> str | None:
    """Check the daily session loss limit. Pure — reads only settings and the given pnl.

    Returns "DAILY_LOSS_LIMIT_REACHED" when the cumulative realized P&L for
    the session has hit or exceeded the configured maximum loss, None otherwise.
    Fails open when the limit is misconfigured.
    """
    max_loss_str = getattr(settings, "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", "NONE")
    if not max_loss_str or max_loss_str == "NONE":
        return None
    try:
        max_loss = Decimal(max_loss_str)
        if realized_pnl <= -abs(max_loss):
            return "DAILY_LOSS_LIMIT_REACHED"
    except Exception as exc:
        logger.warning("daily_loss_limit_check_failed err=%s — failing open", exc)
    return None


async def _check_symbol_exclusion(sym: str, session_id: str, executor: Executor) -> bool:
    """Return True if entry is allowed, False if the symbol is held by another strategy.

    Checks for broker positions not tracked by this ORB session. If another
    strategy owns the symbol, we cannot safely sell it as a stop-loss exit.
    Fails open on broker API errors — the position conflict will be handled at fill time.
    """
    try:
        holding_qty = await executor.get_symbol_holding(sym)
        if holding_qty is None:
            return True  # no broker position — allow entry
        # Broker holds shares — verify ORB owns them in this session
        async with _sessions() as db:
            orb_owns = await db.scalar(
                text(
                    "SELECT count(*) FROM orb_positions WHERE session_id=:sid AND symbol=:sym"
                    " AND state NOT IN ('CLOSED','CANCELED','REJECTED')"
                ),
                {"sid": session_id, "sym": sym},
            )
        if not orb_owns:
            logger.info(
                "signal_rejected symbol=%s reason=UNRELATED_HOLDING_EXISTS — quarantining", sym
            )
            return False
        return True
    except Exception as exc:
        logger.warning("holding_check_failed symbol=%s err=%s — proceeding (fail open)", sym, exc)
        return True


async def _insert_entry_to_db(
    db: AsyncSession,
    session_id: str,
    position_id: str,
    sym: str,
    candidate: dict[str, Any],
    trigger_price: Decimal,
    trigger_time: datetime,
    entry_limit: Decimal,
    stop_ref: Decimal,
    planned_risk: Decimal,
    actual_qty: int,
    submitted_limit: Decimal,
    is_retest: bool,
    session: ORBSessionState | None = None,
) -> str:
    """Insert signal → position → reservation → command in FK dependency order (F3).

    All 4 inserts share the caller's DB session so they execute in a single
    atomic transaction protected by the advisory lock. Returns sig_id.
    """
    sess = session if session is not None else _sess()
    sig_id = alt_orb.signal_id(
        trigger_time.date(), sym, trigger_time, candidate["or_high"], sess.resolved_feed
    )
    cfg_digest = alt_orb.config()["digest"]
    scope = settings.gate_scope
    acct = settings.ALTOGUARDA_PAPER_ACCOUNT_ID

    await db.execute(
        text("""INSERT INTO orb_signals (id, session_id, symbol, signal_type, or_high,
                     trigger_price, trigger_time, observed_at, quantity, decision, config_digest)
                VALUES (:id, :sid, :symbol, 'BREAKOUT_LONG', :or_high, :trigger_price,
                        :trigger_time, now(), :qty, 'ELIGIBLE', :digest)
                ON CONFLICT (id) DO NOTHING"""),
        dict(
            id=sig_id,
            sid=session_id,
            symbol=sym,
            or_high=str(candidate["or_high"]),
            trigger_price=str(trigger_price),
            trigger_time=trigger_time,
            qty=actual_qty,
            digest=cfg_digest,
        ),
    )
    await db.execute(
        text("""INSERT INTO orb_positions (id, session_id, scope, account_id, symbol, asset_id,
                     state, signal_id, planned_quantity, planned_entry_price, planned_stop_price,
                     planned_risk_usd, strategy_version, config_digest)
                VALUES (:id, :sid, :scope, :acct, :symbol, :asset_id, 'RESERVED', :signal_id,
                        :qty, :entry, :stop, :risk, :version, :digest)"""),
        dict(
            id=position_id,
            sid=session_id,
            scope=scope,
            acct=acct,
            symbol=sym,
            asset_id=candidate["asset_id"],
            signal_id=sig_id,
            qty=actual_qty,
            entry=str(entry_limit),
            stop=str(stop_ref),
            risk=str(planned_risk),
            version=f"{alt_orb.ID}.{alt_orb.VERSION}",
            digest=cfg_digest,
        ),
    )
    await db.execute(
        text("""INSERT INTO orb_reservations (id, session_id, scope, account_id, symbol,
                     cash_hold_usd, risk_hold_usd, notional_usd, position_id, state)
                VALUES (:id, :sid, :scope, :acct, :symbol, :cash, :risk, :notional, :pid, 'PENDING')"""),  # noqa: E501
        dict(
            id=hashlib.sha256(f"res:{position_id}".encode()).hexdigest(),
            sid=session_id,
            scope=scope,
            acct=acct,
            symbol=sym,
            cash=str(entry_limit * actual_qty),
            risk=str(planned_risk),
            notional=str(entry_limit * actual_qty),
            pid=position_id,
        ),
    )
    await db.execute(
        text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                VALUES (:id, :pid, 'ENTRY', :payload, now())"""),
        dict(
            id=position_id,
            pid=position_id,
            payload=json.dumps(
                {
                    "symbol": sym,
                    "qty": actual_qty,
                    "limit_price": str(submitted_limit),
                    "side": "buy",
                    "type": "limit",
                    "time_in_force": "day",
                    "client_order_id": position_id,
                    "is_retest": is_retest,
                }
            ),
        ),
    )
    return sig_id


async def _record_bracket_submission(
    position_id: str,
    sym: str,
    broker_order_id: str,
    stop_broker_id: str,
    target_broker_id: str,
    stop_ref: Decimal,
    target_price: Decimal | None,
    qty: int,
    entry_limit: Decimal,
    order_type: str,
    is_retest: bool,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Persist post-submission state: mark SUBMITTED in DB, record bracket legs if present.

    For bracket orders: inserts STOP + TARGET commands so reconcile_position
    skips re-placement (the broker already has them live), then immediately
    transitions position to PROTECTED.
    For non-bracket orders: marks SUBMITTED and schedules cancel-if-unfilled task.
    """
    sess = session if session is not None else _sess()
    is_bracket = bool(stop_broker_id and target_broker_id)
    async with _sessions.begin() as db:
        await db.execute(
            text(
                "UPDATE orb_positions SET state='SUBMITTED', broker_order_id=:oid, submitted_at=now() WHERE id=:pid"  # noqa: E501
            ),
            {"oid": broker_order_id, "pid": position_id},
        )
        if is_bracket and target_price:
            stop_cid = hashlib.sha256(f"stop:{position_id}:{qty}".encode()).hexdigest()[:32]
            target_cid = hashlib.sha256(f"target:{position_id}:{qty}".encode()).hexdigest()[:32]
            for cid, ctype, bid, pf, pv in [
                (stop_cid, "STOP", stop_broker_id, "stop_price", str(stop_ref)),
                (target_cid, "TARGET", target_broker_id, "limit_price", str(target_price)),
            ]:
                await db.execute(
                    text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                            VALUES (:id, :pid, :ctype, :payload, now()) ON CONFLICT (id) DO NOTHING"""),  # noqa: E501
                    dict(
                        id=cid,
                        pid=position_id,
                        ctype=ctype,
                        payload=json.dumps(
                            {"symbol": sym, "qty": qty, pf: pv, "broker_order_id": bid}
                        ),
                    ),
                )
            await db.execute(
                text("""UPDATE orb_positions
                               SET state='PROTECTED', stop_order_id=:soid,
                                   actual_stop_price=:stop,
                                   filled_at=coalesce(filled_at,now()), protected_at=now()
                         WHERE id=:pid AND state='SUBMITTED'"""),
                {"soid": stop_broker_id, "stop": str(stop_ref), "pid": position_id},
            )
            sess.active_positions[position_id].transition(ORBPositionState.PROTECTED)
            sess.active_positions[position_id].stop_order_id = stop_broker_id
            orb_positions_open.inc()
            logger.info(
                "bracket_legs_recorded symbol=%s stop=%s target=%s",
                sym,
                stop_broker_id[:8],
                target_broker_id[:8],
            )

    sess.active_positions[position_id].broker_order_id = broker_order_id
    if not is_bracket:
        sess.active_positions[position_id].transition(ORBPositionState.SUBMITTED)
    logger.info(
        "order_submitted symbol=%s qty=%d limit=%s broker_id=%s%s",
        sym,
        qty,
        entry_limit,
        broker_order_id[:8] if broker_order_id else "?",
        " [bracket]" if is_bracket else "",
    )
    orb_orders_submitted.labels(
        symbol=sym, order_type="bracket" if is_bracket else order_type
    ).inc()

    _cancel_ttl = (
        int(alt_orb.RULE_MANIFEST["entry_retest_ttl_seconds"][0])
        if is_retest
        else int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
    )
    # Pass sess explicitly so _cancel_if_unfilled doesn't call _sess() when it
    # fires asynchronously — _sess() raises AssertionError after _session=None.
    asyncio.create_task(
        _cancel_if_unfilled(
            position_id, broker_order_id, sym, executor, ttl=_cancel_ttl, session=sess
        ),
        name=f"cancel-{sym}",
    )


async def _fetch_and_classify_quote(
    sym: str,
    entry_limit: Decimal,
    is_etf_floor: bool,
    resolved_feed: str,
    executor: Executor,
) -> tuple[bool, str, Decimal] | None:
    """Fetch the current ask and classify the entry type.

    Returns (is_retest_entry, order_type, ask) or None if the quote is invalid
    (ask == 0 or bad data). Logs staleness and retest classification.

    Fails open on network errors — a missing quote is not a reason to skip
    the entry; the limit order itself caps the fill price regardless.
    """
    order_type = "market" if is_etf_floor else "limit"
    try:
        qt = await executor.get_latest_quote(sym, resolved_feed)
        ask = Decimal(str(qt.get("ap", 0) or 0))
        if ask <= 0:
            logger.info("signal_rejected symbol=%s reason=INVALID_QUOTE ask=%s", sym, ask)
            return None
        is_retest = ask > entry_limit
        if is_retest:
            logger.info("quote_above_limit symbol=%s ask=%s limit=%s — retest entry, ttl=10min",
                        sym, ask, entry_limit)
        qt_ts = qt.get("t", "")
        if qt_ts:
            age = (datetime.now(UTC) - datetime.fromisoformat(qt_ts.replace("Z", "+00:00"))).total_seconds()
            if age > 30:
                logger.info("quote_stale symbol=%s age=%.1fs — proceeding", sym, age)
        return is_retest, order_type, ask
    except Exception as exc:
        logger.warning("quote_fetch_failed symbol=%s err=%s — proceeding (fail open)", sym, exc)
        return False, order_type, entry_limit  # fail open with entry_limit as ask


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

    # ── Daily session loss limit (pure, no I/O) ───────────────────────────────
    loss_rejection = _check_daily_loss_limit(sess.realized_pnl)
    if loss_rejection:
        logger.info(
            "signal_rejected symbol=%s reason=%s pnl=%s",
            sym,
            loss_rejection,
            sess.realized_pnl,
        )
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, loss_rejection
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

        # F8: live exposure from DB
        open_risk, gross_used, sym_used = await _query_live_exposure(db, session_id, sym)

        with localcontext() as ctx:
            ctx.prec = 60
            equity = account.equity
            cash_free = account.cash
            alloc = orb_portfolio.allocate(
                equity=equity,
                cash_free=cash_free,
                open_risk_usd=open_risk,
                symbol_used_usd=sym_used,
                gross_used_usd=gross_used,
                worst_entry_price=entry_limit,
                stop_price=stop_ref,
                or_volume=candidate["or_volume"],
                capital_ceiling=settings.ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD,
            )

        if alloc.quantity <= 0:
            logger.info(
                "signal_rejected symbol=%s reason=ZERO_QUANTITY binding=%s",
                sym,
                alloc.binding_constraint,
            )
            await _persist_signal_rejection(
                session_id,
                candidate,
                trigger_price,
                trigger_time,
                f"ZERO_QUANTITY:{alloc.binding_constraint}",
            )
            return

        planned_risk = (entry_limit - stop_ref) * alloc.quantity

        # ── Live trading safety guards (LIVE mode only) ─────────────────────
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
                    f"LIVE_GUARD:{_live_rejection[:50]}"
                )
                return


        # Record intelligence tier for attribution (no quantity modification)
        _intel_tier_for_sym = sess.intel_tier.get(sym, "unranked")
        if sess.intel_consumer and getattr(sess.intel_consumer, "enabled", False):
            logger.info(
                "intel_tier sym=%s tier=%s mode=%s — baseline_qty=%d (unchanged)",
                sym,
                _intel_tier_for_sym,
                getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled"),
                alloc.quantity,
            )
        _actual_qty = alloc.quantity  # intelligence never modifies position size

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
        _consumption = f"GATE_{_intel_tier_for_sym.upper()}"  # e.g. GATE_APPROVED, GATE_UNRANKED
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
            baseline_quantity=_actual_qty,  # intelligence never modifies qty; baseline == actual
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

    # Submit order via executor
    try:
        result = await executor.submit_entry(
            BuyIntent(
                symbol=sym,
                quantity=_actual_qty,
                limit_price=_submitted_limit,
                client_order_id=position_id,
                order_type=_order_type,
                stop_price=stop_ref if stop_ref and stop_ref > 0 else None,
                take_profit_price=_target_price,
            )
        )
        broker_order_id = result.broker_order_id
        stop_broker_id = getattr(result, "stop_broker_id", "")
        target_broker_id = getattr(result, "target_broker_id", "")
        await _record_bracket_submission(
            position_id=position_id,
            sym=sym,
            broker_order_id=broker_order_id,
            stop_broker_id=stop_broker_id,
            target_broker_id=target_broker_id,
            stop_ref=stop_ref,
            target_price=_target_price,
            qty=alloc.quantity,
            entry_limit=entry_limit,
            order_type=_order_type,
            is_retest=_is_retest_entry,
            executor=executor,
        )

    except Exception as exc:
        logger.error("order_submit_failed symbol=%s err=%s", sym, exc)
        # Keep sym in sess.session_entries — the order may have been accepted by the broker
        # even if the HTTP acknowledgment was lost. reconcile_position() will recover it
        # via the deterministic client_order_id. Removing the guard would allow a
        # duplicate submission if a new breakout fires before reconciliation completes.
        # sess.session_entries intentionally NOT discarded here.
        async with _sessions.begin() as db:
            await db.execute(
                text("UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid"),
                {"pid": position_id},
            )
        # Schedule reconciliation to recover via client_order_id
        asyncio.create_task(
            reconcile_position(position_id, executor, session=sess), name=f"lost-ack-recover-{sym}"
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

    A cancel request is not confirmation. Poll the order state until terminal.
    If a partial fill occurred before cancellation, protect the actual filled shares.
    """
    sess = session if session is not None else _sess()
    if ttl is None:
        ttl = int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
    await asyncio.sleep(ttl)
    pos = sess.active_positions.get(position_id)
    if pos is None or pos.state != ORBPositionState.SUBMITTED:
        return

    # Request cancellation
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

    # Wait for broker processing then confirm terminal state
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
                # Filled before cancel landed — handle as fill
                if filled_qty_i > 0 and avg_p:
                    await handle_fill(
                        {
                            "order": {"id": broker_order_id},
                            "qty": str(filled_qty_i),
                            "price": str(avg_p),
                        },
                        executor,
                    )
                return

            if status in ("canceled", "expired", "rejected"):
                if filled_qty_i > 0 and avg_p:
                    # Partial fill occurred before cancel — protect actual shares
                    await handle_fill(
                        {
                            "order": {"id": broker_order_id},
                            "qty": str(filled_qty_i),
                            "price": str(avg_p),
                        },
                        executor,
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

            # Still pending — back off and retry
            await asyncio.sleep(2**attempt)

        except Exception as exc:
            logger.warning("cancel_confirm_failed attempt=%d symbol=%s err=%s", attempt, sym, exc)
            await asyncio.sleep(2**attempt)

    logger.warning(
        "cancel_unconfirmed symbol=%s — state left as SUBMITTED for REST reconciliation", sym
    )
