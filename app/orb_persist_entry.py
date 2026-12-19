"""ORB entry persistence — DB writes for signals, positions, attributions, and bracket submissions.

Handles the FK-ordered inserts (signal → position → reservation → command) and
post-submission state recording. All functions are async and DB-bound.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import ORBPositionState, ORBSessionState
from app.metrics import orb_orders_submitted, orb_positions_open
from app.research import alt_orb

logger = __import__("structlog").get_logger(__name__)


def _sess() -> ORBSessionState:
    """Module-local alias to orb_worker._sess() for the backward-compat fallback."""
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


async def _persist_signal_rejection(
    session_id: str,
    candidate: dict[str, Any],
    trigger_price: Decimal,
    trigger_time: datetime,
    reason: str,
    session: ORBSessionState | None = None,
    lever_effects: list[dict[str, Any]] | None = None,
) -> None:
    """Persist a rejected signal for observability. ``lever_effects`` (0080): for a
    sizing rejection, the levers evaluated up to the step that rejected it."""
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
                         trigger_price, trigger_time, observed_at, decision, config_digest,
                         lever_effects)
                    VALUES (:id, :sid, :symbol, 'BREAKOUT_LONG', :or_high,
                            :trigger_price, :trigger_time, now(), :decision, :digest,
                            CAST(:lever_effects AS jsonb))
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
                    lever_effects=json.dumps(lever_effects or []),
                ),
            )
    except Exception as exc:
        # a lost rejection row is a hole in the audit trail: visible at normal log levels
        logger.warning("signal_rejection_persist_error sym=%s err=%s", candidate["symbol"], exc,
                       exc_info=True)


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
    shadow_quantity: int | None = None,
    lever_effects: list[dict[str, Any]] | None = None,
) -> None:
    """Persist decision attribution in a SEPARATE transaction.

    Records which intelligence tier (approved/doubtful/unranked) this symbol was
    classified as at freeze time, and what consumption result was recorded.
    shadow_quantity is the quantity the doubtful-tier 50% reduction produces (set for
    doubtful symbols in active_paper; None otherwise), whether or not doubtful_sizing
    was applied (it is unless disabled; see lever_effects).
    lever_effects is the ordered per-lever attribution from compute_entry_size
    (LeverEffect.as_dict() each), stored as JSONB (migration 0079; '[]' if None).

    Failure here MUST NOT abort or interrupt the trading transaction.
    Uses its own DB session so a rollback cannot affect orb_positions/commands.
    """
    sess = session if session is not None else _sess()
    import uuid as _uuid

    from app.orb_event_risk_log import log_attribution_event_risk
    from app.services.intelligence_consumer import POLICY_ID, POLICY_VERSION

    # Record alt-agi eligibility + event-calendar flags for this symbol (never raises,
    # never affects the quantities recorded below or the order already submitted).
    log_attribution_event_risk(sess, symbol, signal_id)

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
                        consumption_result, reason_code, intelligence_tier,
                        lever_effects
                    ) VALUES (
                        :id, :session_id, :signal_id, :account_id, :symbol,
                        :cand_snap_id, :cand_digest,
                        :intel_considered, :intel_applied,
                        :receipt_time, now(),
                        :policy_id, :policy_version,
                        :baseline_qty, :shadow_qty, :actual_qty,
                        :consumption_result, :reason_code, :intelligence_tier,
                        CAST(:lever_effects AS jsonb)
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
                    "shadow_qty": shadow_quantity,
                    "actual_qty": actual_quantity,
                    "consumption_result": consumption_result,
                    # reason_code kept for existing readers; intelligence_tier (0068) is the
                    # typed column analytics should use — it was never written before.
                    "reason_code": intelligence_tier,
                    "intelligence_tier": intelligence_tier,
                    "lever_effects": json.dumps(lever_effects or []),
                },
            )
            await _attr_db.commit()
    except Exception as _e:
        logger.warning(
            "attribution_persist_failed signal=%s symbol=%s error=%s",
            signal_id,
            symbol,
            _e,
            exc_info=True,
        )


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
    stop_ref: Decimal,
    qty: int,
    entry_limit: Decimal,
    order_type: str,
    is_retest: bool,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Persist post-submission state: mark SUBMITTED in DB, record the OTO stop leg.

    For OTO orders (entry + stop_loss leg): inserts the STOP command so
    reconcile_position skips re-placement (the broker already has it), then
    transitions the DB position to PROTECTED. No TARGET command — exit_rule is
    stop_or_eod.
    Without a stop leg: marks SUBMITTED; reconcile places the stop after fill.
    Both paths schedule the cancel-if-unfilled TTL task.
    """
    sess = session if session is not None else _sess()
    is_bracket = bool(stop_broker_id)  # OTO entry with a live stop leg
    async with _sessions.begin() as db:
        await db.execute(
            text(
                "UPDATE orb_positions SET state='SUBMITTED', broker_order_id=:oid, submitted_at=now() WHERE id=:pid"  # noqa: E501
            ),
            {"oid": broker_order_id, "pid": position_id},
        )
        if is_bracket:
            stop_cid = hashlib.sha256(f"stop:{position_id}:{qty}".encode()).hexdigest()[:32]
            for cid, ctype, bid, pf, pv in [
                (stop_cid, "STOP", stop_broker_id, "stop_price", str(stop_ref)),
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
            # Do NOT transition in-memory state to PROTECTED here.
            # Keep SUBMITTED so _cancel_if_unfilled fires its TTL cancel if the entry
            # never fills. The DB state is set to PROTECTED above (line 318) so reconcile
            # sees the bracket stop as active (has_active_stop=True). When the entry fills,
            # the fill event routes through reconcile_position which transitions correctly.
            sess.active_positions[position_id].stop_order_id = stop_broker_id
            orb_positions_open.inc()
            logger.info("oto_stop_leg_recorded symbol=%s stop=%s", sym, stop_broker_id[:8])

    sess.active_positions[position_id].broker_order_id = broker_order_id
    if is_bracket:
        sess.session_stats["filled"] = sess.session_stats.get("filled", 0) + 1
    if not is_bracket:
        sess.active_positions[position_id].transition(ORBPositionState.SUBMITTED)
    logger.info(
        "order_submitted symbol=%s qty=%d limit=%s broker_id=%s%s",
        sym,
        qty,
        entry_limit,
        broker_order_id[:8] if broker_order_id else "?",
        " [oto]" if is_bracket else "",
    )
    orb_orders_submitted.labels(
        symbol=sym, order_type="oto" if is_bracket else order_type
    ).inc()

    _cancel_ttl = (
        int(alt_orb.RULE_MANIFEST["entry_retest_ttl_seconds"][0])
        if is_retest
        else int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
    )
    # Pass sess explicitly so _cancel_if_unfilled doesn't call _sess() when it
    # fires asynchronously — _sess() raises AssertionError after _session=None.
    # Lazy import avoids circular dependency (orb_entry imports this module).
    from app.orb_entry import _cancel_if_unfilled

    asyncio.create_task(
        _cancel_if_unfilled(
            position_id, broker_order_id, sym, executor, ttl=_cancel_ttl, session=sess
        ),
        name=f"cancel-{sym}",
    )
