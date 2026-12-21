"""ORB stop protection — stop/target submission, emergency close, and breakeven management.

Extracted from orb_monitor.py. Handles everything related to placing and managing
protective stops after an entry order fills: initial stop placement, profit target
submission, emergency close fallback, and trailing breakeven logic.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from decimal import Decimal
from typing import Any

import httpx
import structlog
from sqlalchemy import text

from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import (
    ExitIntent,
    ORBPositionState,
    ORBSessionState,
    StopIntent,
)
from app.orb_risk import halt_lifted_by_trading, is_halted, mark_suspected_halt
from app.orb_utilities import (
    ORDER_TERMINAL_STATUSES,
    ORDER_WORKING_STATUSES,
    REJECT_HALTED,
    REJECT_INSUFFICIENT_QTY,
    classify_broker_rejection,
    record_order_failure,
)

logger = structlog.get_logger(__name__)

_MAX_STOP_QTY_RETRIES = 3
_HALT_POLL_SECONDS = 5
_HALT_REVERIFY_SECONDS = 30
_HALT_WAIT_MAX_SECONDS = 3600


def _sess() -> ORBSessionState:
    """Return current session — imported from orb_worker at call time to avoid circular import."""
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


async def reconcile_position(
    position_id: str, executor: Executor, session: ORBSessionState | None = None
) -> None:
    """Lazy forwarder — avoids circular import with orb_monitor at module load time."""
    from app.orb_monitor import reconcile_position as _real

    await _real(position_id, executor, session=session)


def _should_move_to_breakeven(
    avg_entry: Decimal,
    actual_stop: Decimal,
    bid: Decimal,
    at_r: Decimal = Decimal("1"),
) -> tuple[bool, Decimal, Decimal]:
    """Return (should_move, risk_per_share, one_r_target) for breakeven stop logic.

    Pure function — no I/O, fully testable.
    Returns should_move=True when bid >= avg_entry + risk_per_share (1R profit).
    Returns False immediately if already at or above breakeven.
    """
    if avg_entry <= 0 or actual_stop <= 0:
        return False, Decimal("0"), Decimal("0")
    if actual_stop >= avg_entry:
        return False, Decimal("0"), Decimal("0")  # already at breakeven
    risk_per_share = avg_entry - actual_stop
    one_r_target = avg_entry + risk_per_share * at_r
    return bid >= one_r_target, risk_per_share, one_r_target


_DEAD_ORDER_STATUSES = ("canceled", "expired", "rejected", "done_for_day")
# An id bound to any of these can never carry a new order: dead ones are refused by the
# broker, and a filled/replaced one is "found" by the 422 duplicate check and treated as
# a successful submit — silently placing nothing.
_USED_ORDER_STATUSES = (*_DEAD_ORDER_STATUSES, "filled", "replaced")


async def usable_client_id(base_key: str, executor: Executor, attempts: int = 20) -> str:
    """Deterministic client_order_id for `base_key` that is not bound to a dead order.

    Alpaca rejects reuse of a client_order_id: a re-submit under an id whose order is dead
    fails forever, and one whose order is filled/replaced is "deduplicated" into a no-op.
    So attempt n uses sha256(base_key[:n]); the first id that is unused or bound to a
    still-WORKING order is returned. A working order keeps its id, so restarts and retries
    stay idempotent (the broker deduplicates instead of placing a second order). Attempt 0
    is sha256(base_key), i.e. ids issued before this helper existed are unchanged.
    """
    cid = ""
    for n in range(attempts):
        key = base_key + (f":{n}" if n else "")
        cid = hashlib.sha256(key.encode()).hexdigest()[:32]
        try:
            existing = await executor.get_order_state(cid)
        except Exception:  # noqa: BLE001 — id probe fails open to the candidate id
            return cid
        if existing is None or existing.status not in _USED_ORDER_STATUSES:
            return cid
    return cid


async def _usable_stop_client_id(position_id: str, qty: int, executor: Executor) -> str:
    """Stop client_order_id for (position, qty) that is not bound to a dead order."""
    return await usable_client_id(f"stop:{position_id}:{qty}", executor)


async def _cancel_emergency_bracket(position_id: str, sym: str, executor: Executor) -> bool:
    """Cancel the bracket stop/target legs before an emergency sell.

    If both the emergency sell and the OCA stop fire, the account ends up short.
    Returns True when any cancel could not be confirmed terminal.
    """
    any_cancel_failed = False
    try:
        async with _sessions() as _db:
            _stop_oid = await _db.scalar(
                text("SELECT stop_order_id FROM orb_positions WHERE id=:pid"),
                {"pid": position_id},
            )
            _target_rows = (
                await _db.execute(
                    text(
                        "SELECT payload FROM orb_commands"
                        " WHERE position_id=:pid AND command_type='TARGET'"
                    ),
                    {"pid": position_id},
                )
            ).mappings().all()
        to_cancel: list[tuple[str, str]] = []
        if _stop_oid:
            to_cancel.append(("stop", await resolve_live_order_id(executor, _stop_oid)))
        for _tr in _target_rows:
            _p = _tr["payload"] if isinstance(_tr["payload"], dict) else json.loads(_tr["payload"] or "{}")
            _tbid = _p.get("broker_order_id") or _p.get("broker_id")
            if _tbid:
                to_cancel.append(("target", _tbid))
        for kind, oid in to_cancel:
            # cancel_order returns False on a 4xx (it does not raise), and a cancel request
            # is not a cancel: a stop still pending_cancel holds the shares, so the close
            # below would be refused. Confirm each one reaches a terminal state.
            if not await _cancel_and_confirm(executor, oid):
                any_cancel_failed = True
                logger.warning(
                    "emergency_bracket_%s_cancel_unconfirmed sym=%s broker=%s — double-sell "
                    "risk elevated; holdings re-checked before each close attempt",
                    kind, sym, oid[:8],
                )
            else:
                logger.info("emergency_bracket_%s_cancelled sym=%s broker=%s", kind, sym, oid[:8])
    except Exception as _exc:
        # Kept broad: the emergency close must proceed whatever the lookup failure was;
        # the traceback exposes an unexpected bug in the cancel path.
        logger.debug("emergency_bracket_cancel_lookup_failed sym=%s err=%s", sym, _exc, exc_info=True)
    return any_cancel_failed


async def _wait_for_halt_lift(sess: ORBSessionState, sym: str, executor: Executor) -> None:
    """Wait (bounded) for a trading halt on `sym` to lift.

    A halted symbol cannot trade; burning the retries now would leave nothing for when
    trading resumes.
    """
    waited = 0
    while is_halted(sess, sym) and waited < _HALT_WAIT_MAX_SECONDS:
        if waited == 0:
            logger.warning("emergency_close_waiting_for_halt sym=%s", sym)
        await asyncio.sleep(_HALT_POLL_SECONDS)
        waited += _HALT_POLL_SECONDS
        if waited % _HALT_REVERIFY_SECONDS == 0 and await halt_lifted_by_trading(
            sess, sym, executor
        ):
            break


async def _recheck_emergency_holding(
    position_id: str,
    sym: str,
    qty: int,
    held_by_others: bool,
    executor: Executor,
    sess: ORBSessionState,
) -> tuple[int, bool] | None:
    """Re-check the broker holding before an emergency sell attempt.

    Returns None when the position is already flat (a reconcile is scheduled), else the
    (possibly reduced) qty and whether the account holds more shares than this position.
    On a lookup failure the inputs are returned unchanged and the attempt proceeds.
    """
    try:
        _held = await executor.get_symbol_holding(sym)
        if _held is None or _held <= 0:
            logger.warning(
                "emergency_close_skip sym=%s held=%s — position already flat", sym, _held
            )
            asyncio.create_task(reconcile_position(position_id, executor, session=sess))
            return None
        if _held < qty:
            qty = _held
        held_by_others = _held > qty
    except Exception as _exc:  # noqa: BLE001 — best-effort pre-check; the sell proceeds
        logger.debug("emergency_close_holding_check_failed sym=%s err=%s — proceeding", sym, _exc)
    return qty, held_by_others


async def _submit_emergency_exit(
    position_id: str,
    sym: str,
    qty: int,
    held_by_others: bool,
    attempt: int,
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """Persist the EMERGENCY_EXIT command, mark RECOVERING, and submit the market sell."""
    # One id for the DB row and the broker order: reconcile counts this sell's fills
    # by the row id (a DELETE /positions close has no client id, so its fills were
    # never counted and the position's remaining shares were overstated).
    exit_cmd_id = await usable_client_id(f"emergency:{position_id}", executor)
    async with _sessions.begin() as db:
        await db.execute(
            text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                 VALUES (:id, :pid, 'EMERGENCY_EXIT', :payload, now())
                 ON CONFLICT (id) DO NOTHING"""),
            dict(
                id=exit_cmd_id,
                pid=position_id,
                payload=json.dumps(
                    {
                        "symbol": sym,
                        "qty": qty,
                        "type": "market",
                        "client_order_id": exit_cmd_id,
                    }
                ),
            ),
        )
        await db.execute(
            text(
                "UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid AND state NOT IN ('EXITING','CLOSED')"  # noqa: E501
            ),
            {"pid": position_id},
        )
    # Mirror into memory: the RECOVERING watchdog (orb_monitor) only sees in-memory
    # state, so without this it never backstopped a failed emergency sell.
    _mem = sess.active_positions.get(position_id)
    if _mem is not None and not _mem.is_terminal() and _mem.state != ORBPositionState.EXITING:
        _mem.transition(ORBPositionState.RECOVERING)
    # Sell exactly min(held, qty) under the tracked id. The holding was re-checked
    # just above and the stop/target cancels were confirmed terminal, so this cannot
    # oversell; it also never sells unrelated shares of the same symbol.
    if held_by_others:
        logger.warning("emergency_close_partial_symbol sym=%s qty=%d — account holds "
                       "more; selling only this position's shares", sym, qty)
    await executor.submit_exit(
        ExitIntent(symbol=sym, quantity=qty, client_order_id=exit_cmd_id)
    )
    logger.warning("emergency_close_submitted symbol=%s attempt=%d", sym, attempt)
    asyncio.create_task(
        reconcile_position(position_id, executor, session=sess),
        name=f"emergency-reconcile-{position_id[:8]}",
    )


def _mark_emergency_exhausted(position_id: str, sym: str, qty: int, sess: ORBSessionState) -> None:
    """Record that the bounded emergency retries failed; alert for manual action."""
    from app.alerting import fire  # noqa: PLC0415

    sess.emergency_exhausted.add(position_id)
    logger.critical(
        "EMERGENCY_CLOSE_EXHAUSTED symbol=%s pid=%s qty=%d — position may be held without a "
        "stop; MANUAL ACTION (not retried again this session)", sym, position_id[:8], qty,
    )
    fire("emergency_close_failed", f"{sym}: emergency close failed 3 times; "
                 "position may be unprotected — manual action", symbol=sym, qty=qty)


async def _emergency_close(
    position_id: str,
    sym: str,
    qty: int,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Emergency market close when stop submission fails.

    Cancels any bracket stop/target orders BEFORE closing to prevent the OCA
    from firing after the emergency close and creating a short position.
    Persists a deterministic EMERGENCY_EXIT command BEFORE posting to the broker, then
    sells min(held, qty) via executor.submit_exit under that tracked client id (the
    holding is re-checked first, so it cannot oversell or sell unrelated shares).
    Bounded retries; routes through reconcile_position() to verify closure.
    """
    sess = session if session is not None else _sess()
    if position_id in sess.emergency_exhausted:
        # Already failed its bounded retries this session (alerted). Re-entering from every
        # reconcile cycle would hammer the broker and starve other positions' stops.
        logger.error("emergency_close_skipped_exhausted sym=%s pid=%s", sym, position_id[:8])
        return

    _any_cancel_failed = await _cancel_emergency_bracket(position_id, sym, executor)
    await _wait_for_halt_lift(sess, sym, executor)

    held_by_others = False
    for attempt in range(3):
        # When a bracket cancel failed the unfilled stop/target is still live at the broker.
        # Wait longer on the first attempt so the holdings re-check below catches it flat
        # before we submit a second sell that would create a short position.
        _wait = 5 if (attempt == 0 and _any_cancel_failed) else 2 ** attempt
        await asyncio.sleep(_wait)
        # Re-check every attempt: the stop/target may fill while we back off, and a market
        # sell against a flat position opens a short.
        rechecked = await _recheck_emergency_holding(
            position_id, sym, qty, held_by_others, executor, sess
        )
        if rechecked is None:
            return
        qty, held_by_others = rechecked
        try:
            await _submit_emergency_exit(
                position_id, sym, qty, held_by_others, attempt, executor, sess
            )
            return
        except Exception as exc:
            # Kept broad: every failure must consume a bounded retry and end in the
            # exhausted alert, never crash the emergency path. Traceback exposes bugs.
            logger.error(
                "emergency_close_failed symbol=%s attempt=%d err=%s", sym, attempt, exc,
                exc_info=True,
            )
            record_order_failure(sym, "emergency_exit", exc)
    _mark_emergency_exhausted(position_id, sym, qty, sess)


async def _cancel_and_confirm(executor: Executor, broker_order_id: str, polls: int = 8) -> bool:
    """Cancel an order and wait until the broker reports it terminal. True when terminal."""
    try:
        await executor.cancel_order(broker_order_id)
    except Exception as exc:  # noqa: BLE001 — best-effort; terminal state is confirmed below
        logger.debug("cancel_request_failed broker=%s err=%s", broker_order_id[:8], exc)
    for _ in range(polls):
        try:
            st = await executor.get_order_state_by_broker_id(broker_order_id)
        except Exception:  # noqa: BLE001 — transient poll failure; the next poll retries
            st = None
        if st is not None and st.status in ORDER_TERMINAL_STATUSES:
            return True
        await asyncio.sleep(1)
    return False


async def _submit_stop_and_persist(
    position_id: str,
    sym: str,
    remaining_shares: int,
    cum_buy_qty: int,
    avg_entry: Decimal,
    actual_stop_price: Decimal,
    stop_cmd_id: str,
    oca_group_id: str,
    active_positions: dict[str, Any],
    executor: Executor,
) -> str | None:
    """Submit stop-loss to broker, persist command + position update. Returns broker_stop_id or None."""
    stop_result = await executor.submit_stop(
        StopIntent(
            symbol=sym,
            quantity=remaining_shares,
            stop_price=actual_stop_price,
            client_order_id=stop_cmd_id,
            oca_group=oca_group_id,
        )
    )
    broker_stop_id = stop_result.broker_order_id
    if not broker_stop_id:
        logger.error("stop_submit_failed symbol=%s — no broker_order_id", sym)
        record_order_failure(sym, "stop", reason="no_broker_order_id")
        return None

    try:
        async with _sessions.begin() as db:
            await db.execute(
                text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                        VALUES (:id, :pid, 'STOP', :payload, now())
                        ON CONFLICT (id) DO UPDATE SET terminal_state=NULL"""),
                dict(
                    id=stop_cmd_id,
                    pid=position_id,
                    payload=json.dumps({
                        "symbol": sym, "qty": remaining_shares,
                        "stop_price": str(actual_stop_price), "broker_order_id": broker_stop_id,
                    }),
                ),
            )
            await db.execute(
                text("""UPDATE orb_positions
                        SET state='PROTECTED', stop_order_id=:soid,
                            actual_quantity=:qty, actual_avg_entry=:entry,
                            actual_stop_price=:stop,
                            filled_at=coalesce(filled_at, now()),
                            protected_at=coalesce(protected_at, now())
                        WHERE id=:pid"""),
                dict(soid=broker_stop_id, qty=cum_buy_qty, entry=str(avg_entry),
                     stop=str(actual_stop_price), pid=position_id),
            )
            await db.execute(
                text("UPDATE orb_reservations SET state='CONSUMED' WHERE position_id=:pid AND state='PENDING'"),  # noqa: E501
                {"pid": position_id},
            )
        if position_id in active_positions:
            pos_obj = active_positions[position_id]
            pos_obj.transition(ORBPositionState.PROTECTED)
            pos_obj.stop_order_id = broker_stop_id
            pos_obj.actual_quantity = cum_buy_qty
        from app.metrics import orb_positions_open
        orb_positions_open.inc()
        logger.info("protection_placed symbol=%s qty=%d stop=%s broker_id=%s",
                    sym, remaining_shares, actual_stop_price, broker_stop_id[:8])
        from app.desk_events import emit as desk_emit  # noqa: PLC0415

        desk_emit("entry.filled", None, position_id=position_id, symbol=sym,
                  quantity=cum_buy_qty, avg_entry=avg_entry, stop=actual_stop_price)
    except Exception as db_exc:
        # Stop IS live at broker and protecting the position. DB will recover on next
        # reconcile via deterministic client_order_id. Do not trigger emergency close.
        logger.error(
            "stop_db_persist_failed symbol=%s err=%s — stop live at broker, reconcile will recover",
            sym, db_exc, exc_info=True,
        )
    # Always return broker_stop_id when stop was submitted — position IS protected
    return broker_stop_id


def _planned_or_actual_stop_price(pos_row: Any) -> Decimal | None:
    """Stop price for a restore: actual_stop_price, else planned_stop_price, else None."""
    if pos_row.get("actual_stop_price"):
        return Decimal(str(pos_row["actual_stop_price"]))
    if pos_row.get("planned_stop_price"):
        return Decimal(str(pos_row["planned_stop_price"]))
    return None


async def _bracket_stop_still_working(
    position_id: str, sym: str, pos_row: Any, executor: Executor
) -> bool:
    """True when the recorded stop order is still WORKING at the broker.

    _accumulate_fill_data may have returned has_active_stop=False due to a stale query or
    bracket leg transitioning — a direct recheck prevents placing a second stop that
    over-commits shares and blocks the target order (403).
    """
    _existing_stop_oid = pos_row.get("stop_order_id")
    if not _existing_stop_oid:
        return False
    try:
        _existing_os = await executor.get_order_state_by_broker_id(_existing_stop_oid)
        if _existing_os and _existing_os.status in ORDER_WORKING_STATUSES:
            logger.info(
                "reconcile_bracket_stop_active pos=%s sym=%s broker_id=%s status=%s"
                " — skipping duplicate stop+target",
                position_id[:8], sym, _existing_stop_oid[:8], _existing_os.status,
            )
            return True
    except Exception as exc:  # noqa: BLE001 — best-effort pre-check; stop placement proceeds
        logger.debug(
            "bracket_stop_recheck_failed pos=%s err=%s — proceeding", position_id[:8], exc
        )
    return False


async def _broker_reports_flat(sym: str, executor: Executor) -> bool:
    """True when the broker positively reports zero shares of `sym` (lookup failure → False).

    Prevents a 403 storm when the bracket stop has already closed the position but the
    DB hasn't caught up yet.
    """
    try:
        held = await executor.get_symbol_holding(sym)
        if held is not None and held <= 0:
            logger.warning(
                "protection_skip symbol=%s — broker holds 0 shares, position already flat", sym
            )
            return True
    except Exception as exc:  # noqa: BLE001 — best-effort pre-check; stop placement proceeds
        logger.debug("holding_check_failed symbol=%s err=%s — proceeding with stop", sym, exc)
    return False


def _handle_stop_forbidden(
    exc: httpx.HTTPStatusError,
    position_id: str,
    sym: str,
    remaining_shares: int,
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """React to a 403 on stop submission: halt wait, bounded re-reconcile, or emergency close."""
    reason = classify_broker_rejection(exc)
    attempts = sess.stop_forbidden_count.get(position_id, 0) + 1
    sess.stop_forbidden_count[position_id] = attempts
    if reason == REJECT_HALTED:
        mark_suspected_halt(sess, sym)
        logger.warning("stop_submit_rejected_halted pid=%s sym=%s", position_id[:8], sym)
        return
    if reason == REJECT_INSUFFICIENT_QTY and attempts <= _MAX_STOP_QTY_RETRIES:
        # Shares are committed to another working sell (usually bracket legs whose
        # IDs were not yet recorded). Reconcile adopts the legs; retry a bounded
        # number of times so a persistent conflict cannot loop forever.
        logger.warning(
            "stop_submit_forbidden pid=%s sym=%s reason=%s attempt=%d — re-reconciling",
            position_id[:8], sym, reason, attempts,
        )
        asyncio.create_task(reconcile_position(position_id, executor, session=sess))
        return
    logger.error(
        "stop_submit_forbidden pid=%s sym=%s reason=%s attempt=%d body=%s"
        " — escalating to emergency close",
        position_id[:8], sym, reason, attempts, exc.response.text[:200],
    )
    asyncio.create_task(
        _emergency_close(position_id, sym, remaining_shares, executor, session=sess)
    )


async def _place_or_restore_stop(
    position_id: str,
    sym: str,
    remaining_shares: int,
    cum_buy_qty: int,
    avg_entry: Decimal,
    pos_row: Any,
    active_positions: dict[str, Any],
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Place or restore a protective stop when no active stop exists.

    Guards against EOD-exit race. Delegates stop submission to
    _submit_stop_and_persist. No profit target is placed (exit_rule = stop_or_eod).
    """
    sess = session if session is not None else _sess()
    if active_positions.get(position_id) and active_positions[position_id].eod_exit_attempted:
        logger.debug("reconcile_skip_protection pos=%s — eod_exit_attempted", position_id[:8])
        return
    if pos_row.get("state") == "EXITING":
        logger.debug("reconcile_skip_protection pos=%s — state=EXITING in DB", position_id[:8])
        return

    actual_stop_price = _planned_or_actual_stop_price(pos_row)

    # Check if the bracket's stop leg is still active at the broker before placing a
    # standalone duplicate.
    if await _bracket_stop_still_working(position_id, sym, pos_row, executor):
        return

    # Verify broker actually holds shares before placing a stop.
    if await _broker_reports_flat(sym, executor):
        return

    if not actual_stop_price or actual_stop_price <= 0:
        logger.error("cannot_protect symbol=%s no_valid_stop_price", sym)
        asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, executor, session=sess))
        return

    stop_cmd_id = await _usable_stop_client_id(position_id, remaining_shares, executor)
    oca_group_id = f"oca-{position_id[:24]}"
    try:
        broker_stop_id = await _submit_stop_and_persist(
            position_id=position_id, sym=sym, remaining_shares=remaining_shares,
            cum_buy_qty=cum_buy_qty, avg_entry=avg_entry, actual_stop_price=actual_stop_price,
            stop_cmd_id=stop_cmd_id, oca_group_id=oca_group_id,
            active_positions=active_positions, executor=executor,
        )
        if not broker_stop_id:
            asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, executor, session=sess))
            return
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            _handle_stop_forbidden(exc, position_id, sym, remaining_shares, executor, sess)
            return
        logger.error("protection_failed symbol=%s err=%s", sym, exc)
        record_order_failure(sym, "stop", exc)
        asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, executor, session=sess))
    except Exception as exc:
        # Kept broad: any stop-submit failure must fall through to the emergency close.
        logger.error("protection_failed symbol=%s err=%s", sym, exc, exc_info=True)
        record_order_failure(sym, "stop", exc)
        asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, executor, session=sess))


async def _reissue_stop_after_cancel(
    position_id: str,
    sym: str,
    remaining_shares: int,
    pos_row: Any,
    executor: Executor,
) -> None:
    """Persist and submit a fresh stop for `remaining_shares` after the old stop was cancelled.

    Resolves the stop price from DB (actual_stop_price) or falls back to
    pos_row.planned_stop_price. Uses a deterministic client_order_id so
    duplicate submissions are idempotent.
    """
    if remaining_shares <= 0:
        return
    async with _sessions() as db:
        sp_row = await db.scalar(
            text("SELECT actual_stop_price FROM orb_positions WHERE id=:pid"),
            {"pid": position_id},
        )
    actual_stop = Decimal(str(sp_row)) if sp_row else None
    if not actual_stop and pos_row.get("planned_stop_price"):
        actual_stop = Decimal(str(pos_row["planned_stop_price"]))
    if not actual_stop:
        # The old stop is already cancelled: returning quietly would leave the shares
        # unprotected. Raise so the caller falls back to an emergency close.
        raise RuntimeError(f"no stop price for {sym} after stop cancel")
    new_stop_cid = await _usable_stop_client_id(position_id, remaining_shares, executor)
    async with _sessions.begin() as db:
        await db.execute(
            text("""INSERT INTO orb_commands
                    (id, position_id, command_type, payload, submitted_at)
                    VALUES (:id, :pid, 'STOP', :payload, now())
                    ON CONFLICT (id) DO UPDATE SET terminal_state=NULL"""),
            dict(
                id=new_stop_cid,
                pid=position_id,
                payload=json.dumps(
                    {
                        "symbol": sym,
                        "qty": remaining_shares,
                        "stop_price": str(actual_stop),
                        "client_order_id": new_stop_cid,
                    }
                ),
            ),
        )
    new_stop_result = await executor.submit_stop(
        StopIntent(
            symbol=sym,
            quantity=remaining_shares,
            stop_price=actual_stop,
            client_order_id=new_stop_cid,
        )
    )
    new_stop_bid = new_stop_result.broker_order_id
    if new_stop_bid:
        async with _sessions.begin() as db:
            await db.execute(
                text("UPDATE orb_positions SET stop_order_id=:soid WHERE id=:pid"),
                {"soid": new_stop_bid, "pid": position_id},
            )
        logger.info(
            "stop_reissued symbol=%s qty=%d stop=%s broker_id=%s",
            sym,
            remaining_shares,
            actual_stop,
            new_stop_bid[:8] if new_stop_bid else "?",
        )


# Cancel outcomes that really free the shares ("replaced" does not: its replacement holds them).
_CANCEL_DONE_STATUSES = frozenset({"canceled", "expired", "rejected", "done_for_day", "filled"})


async def _fix_stop_coverage(
    position_id: str,
    sym: str,
    remaining_shares: int,
    active_stop_broker_id: str,
    pos_row: Any,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Detect stop-quantity mismatch and re-issue the stop if it under-covers owned shares.

    Checks if the active stop covers all remaining shares. If not, cancels it,
    waits for cancellation confirmation, then delegates to _reissue_stop_after_cancel.
    """
    try:
        stop_os = await executor.get_order_state_by_broker_id(active_stop_broker_id)
        if not stop_os:
            return
        stop_remaining_qty = stop_os.planned_qty - stop_os.filled_qty
        if stop_remaining_qty >= remaining_shares:
            return  # stop covers all shares — no action needed

        logger.info(
            "stop_qty_mismatch symbol=%s stop_covers=%d owned=%d — reissuing",
            sym,
            stop_remaining_qty,
            remaining_shares,
        )
        await executor.cancel_order(active_stop_broker_id)
        cs_os = None
        for _ in range(5):
            await asyncio.sleep(1)
            cs_os = await executor.get_order_state_by_broker_id(active_stop_broker_id)
            if cs_os is not None and cs_os.status == "replaced":
                # A breakeven replace raced the cancel: a live replacement stop holds the
                # shares. Reissuing now would 403 (and used to market-sell a protected
                # position); let the next reconcile re-evaluate the live stop.
                logger.warning("stop_coverage_replaced_during_cancel symbol=%s — re-evaluating",
                               sym)
                asyncio.create_task(reconcile_position(position_id, executor, session=session))
                return
            if cs_os is not None and cs_os.status in _CANCEL_DONE_STATUSES:
                break
        else:
            logger.warning("stop_cancel_unconfirmed symbol=%s — skipping reissue (old stop "
                           "still covers what it covered)", sym)
            return
    except Exception as exc:
        logger.warning("stop_coverage_check_failed symbol=%s err=%s", sym, exc, exc_info=True)
        return

    # The old stop is gone. Never reuse the pre-cancel share count: the stop may have
    # (partially) filled while we cancelled it, and a stop for shares already sold opens a
    # short when it triggers. Subtract what it sold meanwhile and cap at the holding.
    sold_during_cancel = max(0, (cs_os.filled_qty if cs_os else 0) - stop_os.filled_qty)
    qty = remaining_shares - sold_during_cancel
    try:
        held = await executor.get_symbol_holding(sym)
        if held is not None:
            qty = min(qty, held)
    except Exception as exc:  # noqa: BLE001 — best-effort cap; reissue proceeds with computed qty
        logger.warning("stop_coverage_holding_check_failed symbol=%s err=%s", sym, exc)
    if qty <= 0:
        logger.info("stop_coverage_flat symbol=%s — old stop sold the shares; no reissue", sym)
        asyncio.create_task(reconcile_position(position_id, executor, session=session))
        return
    try:
        await _reissue_stop_after_cancel(position_id, sym, qty, pos_row, executor)
    except Exception as exc:
        if classify_broker_rejection(exc) == REJECT_INSUFFICIENT_QTY:
            # Another working stop still holds the shares (concurrent reissue): the
            # position is covered — re-evaluate instead of selling it.
            logger.warning("stop_reissue_qty_held symbol=%s qty=%d — another stop holds the "
                           "shares; re-evaluating", sym, qty)
            asyncio.create_task(reconcile_position(position_id, executor, session=session))
            return
        logger.error(
            "stop_reissue_failed symbol=%s qty=%d err=%s — old stop already cancelled; "
            "emergency close", sym, qty, exc, exc_info=True,
        )
        await _emergency_close(position_id, sym, qty, executor, session=session)


async def _update_active_position_quantity(
    position_id: str,
    sym: str,
    cum_buy_qty: int,
    avg_entry: Decimal,
    active_positions: dict[str, Any],
    active_stop_broker_id: str | None,
    remaining_shares: int,
    pos_row: Any,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Update position quantity and fix stop coverage when an active stop already exists.

    Persists the new actual_quantity to DB and updates in-memory state.
    Delegates stop-quantity mismatch detection and re-issue to _fix_stop_coverage.
    """
    async with _sessions.begin() as db:
        await db.execute(
            text(
                "UPDATE orb_positions SET actual_quantity=:qty, actual_avg_entry=:entry WHERE id=:pid"  # noqa: E501
            ),
            dict(qty=cum_buy_qty, entry=str(avg_entry), pid=position_id),
        )
    _pos_obj = active_positions.get(position_id)
    if _pos_obj is not None:
        _pos_obj.actual_quantity = cum_buy_qty

    if not active_stop_broker_id:
        return
    await _fix_stop_coverage(
        position_id=position_id,
        sym=sym,
        remaining_shares=remaining_shares,
        active_stop_broker_id=active_stop_broker_id,
        pos_row=pos_row,
        executor=executor,
        session=session,
    )


# Positions whose breakeven replace was rejected by the broker (4xx). Retrying every
# reconcile cycle cannot succeed and only floods the log; the original stop is intact.
_BREAKEVEN_REJECTED: set[str] = set()


async def resolve_live_order_id(executor: Executor, broker_order_id: str, max_hops: int = 3) -> str:
    """Follow broker replace chains (status "replaced" → replaced_by) to the live order id.

    A stored stop id can be stale if a replace was accepted but its response was lost.
    Returns the input id when the order is not replaced or cannot be looked up.
    """
    oid = broker_order_id
    for _ in range(max_hops):
        try:
            st = await executor.get_order_state_by_broker_id(oid)
        except Exception:  # noqa: BLE001 — unresolvable chain falls back to the input id
            return oid
        if st is None or st.status != "replaced" or not st.replaced_by:
            return oid
        oid = st.replaced_by
    return oid


def _stop_tick(price: Decimal) -> Decimal:
    """Round a breakeven stop UP to the broker tick (sub-penny stops >= $1 are rejected).
    Rounding up keeps the stop at or above entry, i.e. still breakeven-or-better."""
    from decimal import ROUND_UP  # noqa: PLC0415

    tick = Decimal("0.01") if price >= 1 else Decimal("0.0001")
    return price.quantize(tick, rounding=ROUND_UP)


async def _persist_stop_id(position_id: str, stop_price: Decimal, new_oid: str, sess: Any) -> None:
    async with _sessions.begin() as db:
        await db.execute(
            text("""UPDATE orb_positions
                    SET actual_stop_price=:stop, stop_order_id=:soid
                    WHERE id=:pid"""),
            dict(stop=str(stop_price), soid=new_oid, pid=position_id),
        )
    if position_id in sess.active_positions:
        sess.active_positions[position_id].stop_order_id = new_oid


async def _replace_stop_at_breakeven(
    position_id: str,
    sym: str,
    avg_entry: Decimal,
    actual_qty: int,
    stop_oid: str,
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """Move the existing stop to breakeven (avg_entry) with a broker-side replace.

    Submit-new-then-cancel cannot work on Alpaca: the existing stop already holds
    every share, so a second full-quantity stop is rejected for insufficient
    available qty and breakeven silently never happens. PATCH-replace is atomic —
    if the broker rejects it, the original stop is untouched, so the position is
    never left unprotected.
    """
    be_cmd_id = hashlib.sha256(f"be:{position_id}:{actual_qty}".encode()).hexdigest()[:32]
    # Pre-check: verify broker still holds shares before placing the new BE stop.
    # Prevents a dangling stop if the original stop fired between the PROTECTED DB query
    # (in the caller) and now — the position may already be flat.
    try:
        held = await executor.get_symbol_holding(sym)
        if held is not None and held <= 0:
            logger.warning(
                "breakeven_skip symbol=%s — broker holds 0 shares, position already flat", sym
            )
            return
    except Exception as exc:  # noqa: BLE001 — best-effort pre-check; breakeven proceeds
        logger.debug("breakeven_holding_check_failed symbol=%s err=%s — proceeding", sym, exc)

    if position_id in _BREAKEVEN_REJECTED:
        return
    # Re-check after the awaits above: EOD may have taken ownership meanwhile.
    _ap = sess.active_positions.get(position_id)
    if _ap is not None and getattr(_ap, "eod_exit_attempted", False):
        return
    be_price = _stop_tick(avg_entry)
    # The stored id may be stale (replace accepted but response lost) — use the live one.
    live_oid = await resolve_live_order_id(executor, stop_oid)
    if live_oid != stop_oid:
        logger.warning(
            "breakeven_stale_stop_id symbol=%s stored=%s live=%s — repairing",
            sym, stop_oid[:8], live_oid[:8],
        )
        try:
            live_state = await executor.get_order_state_by_broker_id(live_oid)
        except Exception:  # noqa: BLE001 — unknown live state is treated as "not yet replaced"
            live_state = None
        await _persist_stop_id(position_id, be_price, live_oid, sess)
        if live_state is not None:
            return  # already replaced at breakeven by an earlier (ambiguous) attempt
        stop_oid = live_oid

    try:
        be_result = await executor.replace_stop(stop_oid, be_price, client_order_id=be_cmd_id)
        async with _sessions.begin() as db:
            await db.execute(
                text("""UPDATE orb_positions
                        SET actual_stop_price=:stop, stop_order_id=:soid
                        WHERE id=:pid"""),
                dict(stop=str(be_price), soid=be_result.broker_order_id, pid=position_id),
            )
            await db.execute(
                text("""INSERT INTO orb_commands
                        (id, position_id, command_type, payload, submitted_at)
                        VALUES (:id, :pid, 'STOP', :payload, now())
                        ON CONFLICT (id) DO NOTHING"""),
                dict(
                    id=be_cmd_id,
                    pid=position_id,
                    payload=json.dumps(
                        {
                            "symbol": sym,
                            "qty": actual_qty,
                            "stop_price": str(be_price),
                            "broker_order_id": be_result.broker_order_id,
                            "replaces_broker_order_id": stop_oid,
                            "breakeven": True,
                        }
                    ),
                ),
            )
        if position_id in sess.active_positions:
            sess.active_positions[position_id].stop_order_id = be_result.broker_order_id
        logger.info(
            "breakeven_set symbol=%s stop=%.4f qty=%d broker_id=%s",
            sym,
            float(be_price),
            actual_qty,
            be_result.broker_order_id[:8] if be_result.broker_order_id else "?",
        )
    except Exception as exc:
        # Ambiguous outcome (timeout / DB error after an accepted PATCH): ask the broker.
        repaired = await resolve_live_order_id(executor, stop_oid)
        if repaired != stop_oid:
            await _persist_stop_id(position_id, be_price, repaired, sess)
            logger.warning(
                "breakeven_replace_ambiguous_repaired symbol=%s old=%s new=%s err=%s",
                sym, stop_oid[:8], repaired[:8], exc,
            )
            return
        status = getattr(getattr(exc, "response", None), "status_code", None)
        # 408/429 are transient (timeout / rate limit) — retry on the next poll.
        if isinstance(status, int) and 400 <= status < 500 and status not in (408, 429):
            _BREAKEVEN_REJECTED.add(position_id)
            logger.warning(
                "breakeven_replace_rejected symbol=%s status=%s — original stop unchanged; "
                "not retrying for this position", sym, status,
            )
        else:
            logger.error(
                "breakeven_replace_failed symbol=%s err=%s — original stop unchanged", sym, exc,
                exc_info=True,
            )


async def _check_and_move_breakeven(
    position_id: str,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Move the protective stop to breakeven (avg_entry) when unrealized profit >= 1R.

    Called periodically for PROTECTED positions. Never moves stop below entry.
    Uses bid price as a conservative unrealized P&L estimate.
    Fail-safe: any error is logged and ignored — the existing stop remains unchanged.
    Never runs once EOD owns the position: a replace racing the EOD stop cancel
    would leave a live stop holding the shares the EOD market exit needs.
    """
    sess = session if session is not None else _sess()
    _be_r = sess.rules.breakeven_at_r  # RULE_MANIFEST, or this session's playbook
    if _be_r is None:
        return  # disabled by RULE_MANIFEST (matches the validated backtest)
    _ap = sess.active_positions.get(position_id)
    if _ap is not None and getattr(_ap, "eod_exit_attempted", False):
        return
    try:
        async with _sessions() as db:
            pos = (
                (
                    await db.execute(
                        text("""SELECT symbol, actual_avg_entry, actual_stop_price,
                               actual_quantity, stop_order_id, state
                        FROM orb_positions WHERE id=:pid"""),
                        {"pid": position_id},
                    )
                )
                .mappings()
                .one_or_none()
            )

        if not pos or pos.state != ORBPositionState.PROTECTED:
            return
        avg_entry = Decimal(str(pos["actual_avg_entry"] or 0))
        actual_stop = Decimal(str(pos["actual_stop_price"] or 0))
        actual_qty = int(pos["actual_quantity"] or 0)
        stop_oid = pos["stop_order_id"]
        sym = pos["symbol"]

        if not stop_oid or actual_qty <= 0:
            return

        # Fetch current bid (conservative estimate of unrealized P&L)
        try:
            qt = await executor.get_latest_quote(sym, sess.resolved_feed)
            bid = Decimal(str(qt.get("bp", 0) or 0))
        except Exception as exc:  # noqa: BLE001 — quote is optional; stop is left as-is
            logger.debug(
                "trailing_stop_quote_failed symbol=%s err=%s — leaving stop as-is", sym, exc
            )
            return

        should_move, risk_per_share, one_r_target = _should_move_to_breakeven(
            avg_entry, actual_stop, bid, Decimal(str(_be_r))
        )
        if not should_move:
            return  # not yet at 1R profit or already at breakeven

        logger.info(
            "breakeven_trigger symbol=%s bid=%.4f entry=%.4f risk=%.4f 1R_target=%.4f — moving stop",  # noqa: E501
            sym,
            float(bid),
            float(avg_entry),
            float(risk_per_share),
            float(one_r_target),
        )
        await _replace_stop_at_breakeven(
            position_id=position_id,
            sym=sym,
            avg_entry=avg_entry,
            actual_qty=actual_qty,
            stop_oid=stop_oid,
            executor=executor,
            sess=sess,
        )

    except Exception as exc:
        logger.debug("breakeven_check_error pos=%s err=%s", position_id[:8], exc, exc_info=True)
