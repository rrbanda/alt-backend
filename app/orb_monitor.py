"""ORB position reconciliation — the authoritative position state machine.

Owns reconcile_position (the single source of truth for all order types),
periodic REST polling, and EOD exit. Imports stop-protection logic from
orb_stops and fill-event handling from orb_fills; re-exports both so
existing callers (orb_entry, orb_restore, orb_worker) need no import changes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text

from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import ExitIntent, ORBPosition, ORBPositionState, ORBSessionState
from app.metrics import orb_positions_open, orb_reconcile_errors, orb_session_pnl
from app.orb_cleanup import _cancel_residual_order
from app.orb_fills import (
    _accumulate_fill_data,
    _cancel_residual_target,
    _handle_order_terminal,
    _process_position_close,
    handle_fill,
)
from app.orb_risk import is_halted
from app.orb_stops import (
    _check_and_move_breakeven,
    _emergency_close,
    _place_or_restore_stop,
    _should_move_to_breakeven,
    _submit_stop_and_persist,
    _update_active_position_quantity,
)
from app.orb_utilities import (
    ORDER_DEAD_STATUSES,
    ORDER_TERMINAL_STATUSES,
    ORDER_WORKING_STATUSES,
    classify_exit,
    next_consecutive_losses,
)

logger = structlog.get_logger(__name__)

# Re-export so existing callers need no import changes
__all__ = [
    "reconcile_position",
    "handle_fill",
    "_handle_order_terminal",
    "_should_move_to_breakeven",
    "_emergency_close",
    "_check_and_move_breakeven",
    "_accumulate_fill_data",
    "_cancel_residual_target",
    "_process_position_close",
    "_place_or_restore_stop",
    "_submit_stop_and_persist",
    "_update_active_position_quantity",
    "_poll_orders_fallback",
    "_periodic_reconciliation",
    "_eod_exit_one_position",
    "_cancel_residual_order",
]


def _sess() -> ORBSessionState:
    """Return current session — imported from orb_worker at call time to avoid circular import."""
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


async def _load_position_records(position_id: str) -> tuple[list[Any], Any]:
    """Return (orb_commands rows, orb_positions row or None) for a position."""
    async with _sessions() as db:
        cmd_rows = (
            (
                await db.execute(
                    text("""SELECT id, command_type, payload, terminal_state
                    FROM orb_commands WHERE position_id=:pid ORDER BY submitted_at"""),
                    {"pid": position_id},
                )
            )
            .mappings()
            .all()
        )

        pos_row = (
            (
                await db.execute(
                    text("""SELECT symbol, state, actual_quantity, actual_avg_entry,
                           actual_stop_price, broker_order_id, stop_order_id, session_id,
                           planned_quantity, planned_entry_price, planned_stop_price, planned_risk_usd
                    FROM orb_positions WHERE id=:pid"""),
                    {"pid": position_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    return list(cmd_rows), pos_row


async def _adopt_bracket_legs(
    position_id: str,
    cmd_rows: list[Any],
    pos_row: Any,
    executor: Executor,
    sess: ORBSessionState,
) -> bool:
    """Record broker-assigned bracket leg IDs that were never persisted (lost entry ack).

    Alpaca gives bracket stop/target legs their own client_order_ids, so they cannot be
    found by our deterministic IDs. Without this, reconcile sees no stop, tries to place a
    standalone one (403: shares held by the legs) and the position is never protected or
    exitable. Returns True when legs were adopted and the caller should reload records.
    """
    if pos_row.get("state") not in ("SUBMITTED", "RECOVERING"):
        return False
    if any(c["command_type"] in ("STOP", "TARGET") for c in cmd_rows):
        return False
    if not any(c["command_type"] == "ENTRY" for c in cmd_rows):
        return False
    try:
        entry_os = await executor.get_order_state(position_id)
    except Exception as exc:
        logger.debug("bracket_leg_lookup_failed pos=%s err=%s", position_id[:8], exc, exc_info=True)
        return False
    if entry_os is None or not entry_os.stop_leg_id:
        return False

    sym = pos_row["symbol"]
    qty = int(pos_row.get("planned_quantity") or entry_os.planned_qty or 0)
    stop_price = pos_row.get("actual_stop_price") or pos_row.get("planned_stop_price")
    legs = [("STOP", "stop", entry_os.stop_leg_id)]
    if entry_os.target_leg_id:
        legs.append(("TARGET", "target", entry_os.target_leg_id))
    async with _sessions.begin() as db:
        for ctype, prefix, leg_id in legs:
            await db.execute(
                text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                        VALUES (:id, :pid, :ctype, :payload, now()) ON CONFLICT (id) DO NOTHING"""),
                dict(
                    id=hashlib.sha256(f"{prefix}:{position_id}:{qty}".encode()).hexdigest()[:32],
                    pid=position_id,
                    ctype=ctype,
                    payload=json.dumps(
                        {"symbol": sym, "qty": qty, "broker_order_id": leg_id, "adopted": True}
                    ),
                ),
            )
        await db.execute(
            text("""UPDATE orb_positions
                    SET state='PROTECTED', broker_order_id=coalesce(broker_order_id, :oid),
                        stop_order_id=:soid,
                        actual_stop_price=coalesce(actual_stop_price, :stop),
                        submitted_at=coalesce(submitted_at, now()),
                        protected_at=coalesce(protected_at, now())
                    WHERE id=:pid AND state IN ('SUBMITTED','RECOVERING')"""),
            dict(
                oid=entry_os.broker_order_id,
                soid=entry_os.stop_leg_id,
                stop=str(stop_price) if stop_price else None,
                pid=position_id,
            ),
        )
    logger.warning(
        "bracket_legs_adopted pos=%s sym=%s entry=%s stop=%s target=%s",
        position_id[:8], sym, entry_os.broker_order_id[:8],
        entry_os.stop_leg_id[:8], entry_os.target_leg_id[:8] if entry_os.target_leg_id else "-",
    )

    pos = sess.active_positions.get(position_id)
    if pos is not None:
        pos.broker_order_id = pos.broker_order_id or entry_os.broker_order_id
        pos.stop_order_id = entry_os.stop_leg_id
        if pos.state == ORBPositionState.RECOVERING:
            pos.transition(ORBPositionState.SUBMITTED)
    entry_open = entry_os.status not in ORDER_TERMINAL_STATUSES
    if pos_row.get("state") == "RECOVERING" and entry_open and entry_os.filled_qty == 0:
        # The lost-ack path never scheduled the entry TTL cancel.
        from app.orb_entry import _cancel_if_unfilled

        asyncio.create_task(
            _cancel_if_unfilled(
                position_id, entry_os.broker_order_id, sym, executor, session=sess
            ),
            name=f"cancel-adopted-{sym}",
        )
    return True


async def _cover_oversold(
    position_id: str,
    sym: str,
    excess: int,
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """Buy back an accidental short created by overlapping sells (stop/target/exit races).

    Long-only strategy: a negative broker holding in an ORB symbol is always an error.
    """
    logger.error(
        "oversold_detected pos=%s sym=%s excess_sold=%d", position_id[:8], sym, excess
    )
    orb_reconcile_errors.inc()
    if sym in sess.short_cover_attempted:
        return
    try:
        held = await executor.get_symbol_holding(sym)
    except Exception as exc:
        logger.error("oversold_holding_check_failed sym=%s err=%s", sym, exc, exc_info=True)
        return
    if held is None or held >= 0:
        return
    sess.short_cover_attempted.add(sym)
    try:
        accepted = await executor.close_position(sym)
    except Exception as exc:
        logger.error("short_cover_failed sym=%s qty=%d err=%s — MANUAL ACTION", sym, held, exc, exc_info=True)
        return
    if accepted:
        logger.error("short_cover_submitted sym=%s qty=%d", sym, -held)
    else:
        logger.error("short_cover_rejected sym=%s qty=%d — MANUAL ACTION", sym, -held)


def _pnl_fallback_prices(
    pos_row: Any, avg_entry: Decimal, avg_exit: Decimal
) -> tuple[Decimal, Decimal]:
    """Conservative (entry, exit) when a fill price is missing: the higher of the known
    entry and the plan, and the lower of the known exit and the protective stop."""

    def _d(v: Any) -> Decimal:
        try:
            return Decimal(str(v)) if v not in (None, "") else Decimal("0")
        except (ArithmeticError, ValueError, TypeError):
            logger.debug("pnl_fallback_price_unparseable value=%r", v)
            return Decimal("0")

    planned_entry = _d(pos_row.get("planned_entry_price"))
    stop = _d(pos_row.get("actual_stop_price")) or _d(pos_row.get("planned_stop_price"))
    entry = avg_entry if avg_entry > 0 else planned_entry
    exit_ = avg_exit if avg_exit > 0 else stop
    if avg_exit <= 0 and stop > 0 and entry > 0:
        exit_ = min(stop, entry)
    return entry, exit_


def _book_session_pnl(
    sess: ORBSessionState,
    sym: str,
    pnl_gross: Decimal,
    cum_buy_qty: int,
    sell_fills_by_type: dict[str, int],
) -> None:
    """Accumulate a first-close trade into the session P&L and dashboard counters."""
    sess.realized_pnl += pnl_gross
    orb_session_pnl.set(float(sess.realized_pnl))
    sess.session_stats["gross_pnl"] = sess.session_stats.get("gross_pnl", 0) + int(
        round(pnl_gross * 100)
    )
    # Exit counters (stopped / eod / emergency / target_hit / unknown) come from
    # which sell order actually filled, never from the P&L sign. "losses" is the
    # displayed total of losing closes, whatever the exit; "consecutive_losses" is
    # the current losing streak fed to the LIVE-only run_all_live_guards() circuit
    # breaker. An entry that never filled closes with no shares: no exit to count.
    reason = classify_exit(sell_fills_by_type) if cum_buy_qty > 0 else "no_fill"
    if cum_buy_qty > 0:
        sess.session_stats[reason] = sess.session_stats.get(reason, 0) + 1
    if pnl_gross < 0:
        sess.session_stats["losses"] = sess.session_stats.get("losses", 0) + 1
    sess.session_stats["consecutive_losses"] = next_consecutive_losses(
        int(sess.session_stats.get("consecutive_losses", 0)), pnl_gross, cum_buy_qty
    )
    logger.info(
        "session_pnl_update symbol=%s trade_pnl=%s cumulative=%s exit_reason=%s",
        sym,
        pnl_gross,
        sess.realized_pnl,
        reason,
    )


async def _close_and_account(
    position_id: str,
    sym: str,
    pos_row: Any,
    cum_buy_qty: int,
    cum_sell_qty: int,
    avg_entry: Decimal,
    avg_exit: Decimal,
    sell_fills_by_type: dict[str, int],
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """Flat position with every entry terminal: CLOSED + P&L + release reservations."""
    if cum_buy_qty > 0 and not (avg_exit > 0 and avg_entry > 0):
        # Never book 0: the daily loss limit sums these. Fall back to the conservative
        # known prices (planned entry, protective stop) so a missing price cannot hide
        # a loss.
        fb_entry, fb_exit = _pnl_fallback_prices(pos_row, avg_entry, avg_exit)
        logger.error(
            "pnl_missing_fill_price pos=%s sym=%s avg_entry=%s avg_exit=%s"
            " buy_qty=%d sell_qty=%d — using conservative entry=%s exit=%s",
            position_id[:8], sym, avg_entry, avg_exit, cum_buy_qty, cum_sell_qty,
            fb_entry, fb_exit,
        )
        avg_entry, avg_exit = fb_entry, fb_exit
    pnl_gross = (
        (avg_exit - avg_entry) * cum_buy_qty if avg_exit > 0 and avg_entry > 0 else Decimal("0")
    )
    was_first_close = await _process_position_close(
        position_id,
        sym,
        cum_buy_qty,
        avg_entry,
        pnl_gross,
        pos_row,
        sess.active_positions,
        executor,
    )
    # Accumulate session P&L only when this call performed the first CLOSED transition.
    # Concurrent reconcile_position tasks can both reach this branch before either
    # commits the CLOSED transition — _process_position_close returns False for the
    # duplicate, preventing P&L double-counting that would skew the daily loss limit.
    if was_first_close:
        _book_session_pnl(sess, sym, pnl_gross, cum_buy_qty, sell_fills_by_type)


async def _confirm_protected(
    position_id: str,
    sym: str,
    pos_row: Any,
    all_entries_terminal: bool,
    active_stop_broker_id: str | None,
    sess: ORBSessionState,
) -> None:
    """A stop is confirmed working: mark the position PROTECTED in memory and in the DB."""
    # If a prior race (fill event vs bracket commit) left the position in RECOVERING
    # but the stop is now confirmed active, restore PROTECTED so EOD and the
    # RECOVERING watchdog operate correctly.
    # active_stop_broker_id may be None when has_active_stop was set via the
    # conservative exception path (fix #2) — use stop_order_id from pos_row as fallback.
    _stop_evidence = active_stop_broker_id or pos_row.get("stop_order_id")
    # Entry complete and a stop is working: the position is protected. OTO entries are
    # kept SUBMITTED in memory until here (so the TTL cancel can fire on no fill);
    # without this transition breakeven, which requires PROTECTED, never ran for them.
    _mem = sess.active_positions.get(position_id)
    if (
        all_entries_terminal
        and _mem is not None
        and _stop_evidence
        and _mem.state in (ORBPositionState.SUBMITTED, ORBPositionState.RECOVERING)
        and not getattr(_mem, "eod_exit_attempted", False)
    ):
        _mem.transition(ORBPositionState.PROTECTED)
        logger.info("position_protected pid=%s sym=%s stop=%s", position_id[:8], sym,
                    (_stop_evidence or "?")[:8])
    if pos_row.get("state") == "RECOVERING" and _stop_evidence:
        async with _sessions.begin() as _db:
            await _db.execute(
                text(
                    "UPDATE orb_positions SET state='PROTECTED'"
                    " WHERE id=:pid AND state='RECOVERING'"
                ),
                {"pid": position_id},
            )
        logger.info(
            "reconcile_recovering_restored pid=%s sym=%s stop=%s"
            " — stop confirmed active, state→PROTECTED",
            position_id[:8], sym,
            active_stop_broker_id[:8] if active_stop_broker_id else "?",
        )


async def _load_and_adopt(
    position_id: str, executor: Executor, sess: ORBSessionState
) -> tuple[list[Any], Any]:
    """Load the position's records, adopting unrecorded bracket legs (then reloading)."""
    cmd_rows, pos_row = await _load_position_records(position_id)
    if not pos_row:
        return cmd_rows, pos_row
    if await _adopt_bracket_legs(position_id, cmd_rows, pos_row, executor, sess):
        cmd_rows, pos_row = await _load_position_records(position_id)
    return cmd_rows, pos_row


async def reconcile_position(
    position_id: str,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Single authoritative reconciliation for all order types (ENTRY/STOP/EXIT/EMERGENCY_EXIT).

    Fetches all orb_commands for the position, queries the broker for each by
    client_order_id, accumulates cumulative buy and sell fills, computes
    remaining_shares = SUM(ENTRY fills) - SUM(STOP+EXIT fills), then:
    - If remaining == 0 and all ENTRY orders terminal → CLOSED + P&L + release reservations.
    - If remaining > 0 and all ENTRY terminal but no active stop → place/restore stop.
    - If remaining > 0 and active stop present → update DB actual_quantity.

    Never uses planned_quantity or event-level quantities. Never substitutes
    client_order_id for broker_order_id in DB records.
    """
    sess = session if session is not None else _sess()
    cmd_rows, pos_row = await _load_and_adopt(position_id, executor, sess)
    if not pos_row:
        return

    sym = pos_row["symbol"]
    sell_fills_by_type: dict[str, int] = {}
    (
        cum_buy_qty,
        cum_buy_cost,
        cum_sell_qty,
        cum_sell_proceeds,
        all_entries_terminal,
        has_active_stop,
        active_stop_broker_id,
    ) = await _accumulate_fill_data(
        list(cmd_rows), pos_row, executor, sell_fills_by_type=sell_fills_by_type
    )
    if cum_sell_qty > cum_buy_qty:
        await _cover_oversold(position_id, sym, cum_sell_qty - cum_buy_qty, executor, sess)
    remaining_shares = max(0, cum_buy_qty - cum_sell_qty)
    avg_entry = (cum_buy_cost / cum_buy_qty) if cum_buy_qty > 0 else Decimal("0")
    avg_exit = (cum_sell_proceeds / cum_sell_qty) if cum_sell_qty > 0 else Decimal("0")

    # Alpaca activates OTO stop legs only once the entry is COMPLETELY filled. A partially
    # filled entry that is still working leaves the filled shares with no live stop until
    # it completes or its TTL cancels it (up to 10 min for retests). Cancel the unfilled
    # remainder now: the inactive leg is cancelled with it, and the cancel path routes the
    # partial fill back here, which places a standalone stop for exactly the shares held.
    # (A standalone stop next to the pending leg would double-cover the shares if the
    # entry later completed.)
    if cum_buy_qty > 0 and not all_entries_terminal:
        await _cancel_partial_entry_remainder(position_id, sym, pos_row, executor, sess)

    logger.debug(
        "reconcile pos=%s sym=%s remaining=%d buy=%d sell=%d all_entry_terminal=%s has_stop=%s",
        position_id[:8],
        sym,
        remaining_shares,
        cum_buy_qty,
        cum_sell_qty,
        all_entries_terminal,
        has_active_stop,
    )

    if remaining_shares == 0 and all_entries_terminal:
        await _close_and_account(
            position_id, sym, pos_row, cum_buy_qty, cum_sell_qty, avg_entry, avg_exit,
            sell_fills_by_type, executor, sess,
        )
        return

    if remaining_shares > 0 and all_entries_terminal and not has_active_stop:
        # Only place stop when we're certain no active stop exists — the
        # bracket_legs_recorded log confirms if one was already set at submit time.
        logger.info(
            "reconcile_placing_stop pos=%s sym=%s remaining=%d "
            "entries_terminal=%s has_active_stop=%s",
            position_id[:8], sym, remaining_shares, all_entries_terminal, has_active_stop,
        )
        await _place_or_restore_stop(
            position_id,
            sym,
            remaining_shares,
            cum_buy_qty,
            avg_entry,
            pos_row,
            sess.active_positions,
            executor,
            session=sess,
        )

    elif remaining_shares > 0 and has_active_stop:
        await _confirm_protected(
            position_id, sym, pos_row, all_entries_terminal, active_stop_broker_id, sess
        )
        await _update_active_position_quantity(
            position_id,
            sym,
            cum_buy_qty,
            avg_entry,
            sess.active_positions,
            active_stop_broker_id,
            remaining_shares,
            pos_row,
            executor,
            session=sess,
        )


async def strategy_remaining_shares(position_id: str, executor: Executor) -> int | None:
    """Shares this position still owns per its own broker fills (bought - sold).

    Exit sizes must never exceed this: the account may hold other shares of the same
    symbol (manual trades), and min(entry qty, account holding) would sell those after a
    partial exit. None when the position or its fills cannot be read.
    """
    try:
        cmd_rows, pos_row = await _load_position_records(position_id)
        if not pos_row:
            return None
        acc = await _accumulate_fill_data(list(cmd_rows), pos_row, executor)
    except Exception as exc:
        logger.warning("strategy_remaining_failed pid=%s err=%s", position_id[:8], exc, exc_info=True)
        return None
    return max(0, acc[0] - acc[2])


PARTIAL_ENTRY_GRACE_SECONDS = 5


async def _cancel_partial_entry_remainder(
    position_id: str,
    sym: str,
    pos_row: Any,
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """Protect a partially filled entry whose OTO leg cannot activate (once per position).

    A limit entry often fills in several prints within milliseconds; cancelling at the
    first print would systematically shrink positions. So wait a short grace period,
    then act only if the BROKER still reports the entry partially filled and working.
    """
    if position_id in sess.partial_entry_cancels:
        return
    mem = sess.active_positions.get(position_id)
    if mem is not None and getattr(mem, "eod_exit_attempted", False):
        return  # EOD owns the position and cancels entries itself
    bid = pos_row.get("broker_order_id")
    if not bid:
        return
    sess.partial_entry_cancels.add(position_id)

    async def _grace_then_protect() -> None:
        await asyncio.sleep(PARTIAL_ENTRY_GRACE_SECONDS)
        try:
            entry = await executor.get_order_state_by_broker_id(bid)
        except Exception as exc:
            logger.warning("partial_entry_check_failed sym=%s err=%s", sym, exc, exc_info=True)
            sess.partial_entry_cancels.discard(position_id)  # let a later reconcile retry
            return
        if entry is None or entry.status in ORDER_TERMINAL_STATUSES or entry.filled_qty <= 0:
            return  # completed (leg now active), cancelled, or nothing filled
        logger.warning(
            "partial_entry_unprotected sym=%s pid=%s filled=%d/%d — OTO stop leg stays "
            "inactive until the entry fills completely; cancelling the remainder so the "
            "filled shares get a live stop", sym, position_id[:8], entry.filled_qty,
            entry.planned_qty,
        )
        try:
            await executor.cancel_order(bid)
        except Exception as exc:  # the poll below still confirms the terminal state
            logger.warning("partial_entry_cancel_failed sym=%s err=%s", sym, exc, exc_info=True)
        # Poll to terminal, then reconcile (places the standalone stop for the filled
        # shares). Reconcile again shortly after: the cancelled leg may still be
        # pending_cancel on the first pass.
        for _ in range(15):
            await asyncio.sleep(1)
            try:
                os = await executor.get_order_state_by_broker_id(bid)
            except Exception as exc:  # noqa: BLE001 — transient poll miss; retried next second
                logger.debug("partial_entry_poll_failed sym=%s err=%s", sym, exc)
                continue
            if os is not None and os.status in ORDER_TERMINAL_STATUSES:
                await reconcile_position(position_id, executor, session=sess)
                await asyncio.sleep(3)
                await reconcile_position(position_id, executor, session=sess)
                return
        logger.error(
            "partial_entry_cancel_unconfirmed sym=%s pid=%s — still not terminal after 15s; "
            "periodic reconcile keeps checking", sym, position_id[:8],
        )

    task = asyncio.create_task(_grace_then_protect(), name=f"orb-partial-protect-{sym}")
    sess.background_tasks.add(task)
    task.add_done_callback(sess.background_tasks.discard)


async def _poll_orders_fallback(
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """REST polling fallback when WebSocket trade updates are unavailable.

    Covers BOTH SUBMITTED (entry fill) and PROTECTED (stop fill) states so that
    fills arriving during a WebSocket reconnect window are never permanently missed.
    Without the PROTECTED check, a stop fill during a 1–30s reconnect gap would leave
    the position permanently PROTECTED in DB with shares already sold at broker.
    """
    sess = session if session is not None else _sess()
    while True:
        try:
            orders = await executor.get_all_orders(status="all", limit=100)
            order_map = {o.get("id", ""): o for o in orders}

            for pid, pos in list(sess.active_positions.items()):
                pos_state = pos.state

                # --- Entry fill check (SUBMITTED positions) ---
                if pos_state == "SUBMITTED":
                    oid = pos.broker_order_id
                    order = order_map.get(oid)
                    if order:
                        status = order.get("status", "")
                        if status in ("filled", "partially_filled"):
                            await handle_fill(
                                {
                                    "order": {"id": oid},
                                    "qty": str(order.get("filled_qty", 0)),
                                    "price": str(order.get("filled_avg_price", "0")),
                                    "event": "fill" if status == "filled" else "partial_fill",
                                },
                                executor,
                                session=sess,
                            )
                        elif status in ORDER_DEAD_STATUSES:
                            await _handle_order_terminal(oid, status, executor, session=sess)

                # --- Stop fill check (PROTECTED positions) ---
                # Catches stop fills that arrived during a WebSocket reconnect gap.
                elif pos_state == "PROTECTED":
                    stop_oid = pos.stop_order_id
                    if stop_oid and stop_oid in order_map:
                        stop_order = order_map[stop_oid]
                        stop_status = stop_order.get("status", "")
                        if stop_status in ("filled", "partially_filled"):
                            logger.info(
                                "poll_fallback_stop_fill detected pid=%s stop_id=%s",
                                pid[:8],
                                stop_oid[:8],
                            )
                            await handle_fill(
                                {
                                    "order": {"id": stop_oid},
                                    "qty": str(stop_order.get("filled_qty", 0)),
                                    "price": str(stop_order.get("filled_avg_price", "0")),
                                    "event": "fill",
                                },
                                executor,
                                session=sess,
                            )

        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("order_poll_error err=%s", exc, exc_info=True)
        await asyncio.sleep(5)


async def _guarded_stale_sweep(sweep: Any, executor: Executor, sess: ORBSessionState) -> None:
    try:
        await sweep(executor, session=sess)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("stale_entry_sweep_failed err=%s", exc, exc_info=True)


async def _write_heartbeat(sess: ORBSessionState) -> None:
    """Heartbeat (last_active_at + dashboard stats) for /live/worker-status."""
    try:
        async with _sessions.begin() as db:
            await db.execute(
                text(
                    "UPDATE orb_sessions"
                    " SET last_active_at=now(), session_stats=:stats"
                    " WHERE id=:sid"
                ),
                {
                    "sid": sess.session_id,
                    "stats": json.dumps({
                        k: round(v / 100, 2) if k == "gross_pnl" else v
                        for k, v in sess.session_stats.items()
                    }),
                },
            )
    except Exception as exc:  # noqa: BLE001 — telemetry only; retried next cycle
        logger.debug("heartbeat_write_failed err=%s", exc)


async def _breakeven_tick(pid: str, executor: Executor, sess: ORBSessionState) -> None:
    """Breakeven check: move stop to entry price after 1R profit."""
    _pos_check = sess.active_positions.get(pid)
    if (
        _pos_check
        and _pos_check.state == ORBPositionState.PROTECTED
        and not _pos_check.eod_exit_attempted
    ):
        try:
            await _check_and_move_breakeven(pid, executor, session=sess)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("breakeven_check_failed pid=%s err=%s", pid[:8], exc, exc_info=True)


async def _recovering_db_quantity(pid: str) -> int:
    db_qty_row = None
    try:
        async with _sessions() as _db:
            db_qty_row = await _db.scalar(
                text("SELECT actual_quantity FROM orb_positions WHERE id=:pid"),
                {"pid": pid},
            )
    except Exception as _exc:
        logger.warning(
            "recovering_qty_lookup_failed pid=%s err=%s", pid[:8], _exc, exc_info=True
        )
    return int(db_qty_row or 0)


async def _recovering_watchdog(pid: str, executor: Executor, sess: ORBSessionState) -> None:
    """RECOVERING watchdog: escalate a position stuck in RECOVERING > 2 minutes."""
    pos = sess.active_positions.get(pid)
    if pos and pos.state == ORBPositionState.RECOVERING and is_halted(sess, pos.symbol):
        # Orders cannot execute during a halt — restart the clock on resume.
        pos.recovering_since = None
        return
    if not (pos and pos.state == ORBPositionState.RECOVERING):
        return
    recovering_since = pos.recovering_since
    if recovering_since is None:
        sess.active_positions[pid].recovering_since = datetime.now(UTC)
        return
    if (datetime.now(UTC) - recovering_since).total_seconds() <= 120:
        return
    logger.error(
        "recovering_watchdog_alert pid=%s symbol=%s — RECOVERING for >2min,"
        " escalating to emergency close",
        pid[:8],
        pos.symbol,
    )
    orb_reconcile_errors.inc()
    # _place_or_restore_stop has already failed repeatedly — emergency
    # close is the last resort to get the position off the books.
    from app.orb_stops import _emergency_close

    db_qty = await _recovering_db_quantity(pid)
    # Restart the clock: escalate again only if still stuck later,
    # not every 30 s cycle.
    pos.recovering_since = datetime.now(UTC)
    if db_qty > 0 and await _bracket_stop_working(pid, executor):
        # A lost-ack entry whose OTO stop leg is live at the broker is protected; only its
        # leg adoption is lagging. An emergency sell would be refused (the leg holds the
        # shares) and end in a false EXHAUSTED alert. reconcile_position adopts the leg.
        logger.warning("recovering_watchdog_deferred pid=%s symbol=%s — bracket stop leg "
                       "working at the broker; awaiting adoption", pid[:8], pos.symbol)
        return
    if db_qty > 0:
        asyncio.create_task(
            _emergency_close(pid, pos.symbol, db_qty, executor, session=sess),
            name=f"recovering-emergency-{pid[:8]}",
        )
    else:
        await _release_recovering_without_order(pid, pos, executor, sess)


async def _bracket_stop_working(pid: str, executor: Executor) -> bool:
    """True only when the broker confirms the entry's OTO stop leg is working. Any lookup
    failure answers False, so the watchdog escalates exactly as before."""
    try:
        entry_os = await executor.get_order_state(pid)
        if entry_os is None or not entry_os.stop_leg_id:
            return False
        leg = await executor.get_order_state_by_broker_id(entry_os.stop_leg_id)
    except Exception as exc:  # noqa: BLE001 — best-effort check; False keeps the escalation
        logger.debug("recovering_stop_leg_check_failed pid=%s err=%s", pid[:8], exc)
        return False
    return leg is not None and leg.status in ORDER_WORKING_STATUSES


async def _reconcile_tick(pid: str, executor: Executor, sess: ORBSessionState) -> None:
    """One periodic pass for one position: reconcile, breakeven, RECOVERING watchdog."""
    try:
        await reconcile_position(pid, executor, session=sess)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("periodic_reconcile_error pid=%s err=%s", pid[:8], exc, exc_info=True)
        orb_reconcile_errors.inc()
    await _breakeven_tick(pid, executor, sess)
    try:
        await _recovering_watchdog(pid, executor, sess)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # one position's watchdog failure must not skip the remaining positions this cycle
        logger.error("recovering_watchdog_error pid=%s err=%s", pid[:8], exc, exc_info=True)
        orb_reconcile_errors.inc()


async def _periodic_reconciliation(
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """REST reconciliation every 30 s for all active positions.

    Runs alongside the WebSocket trade-update stream throughout the session.
    Catches missed events, recovers from connection drops and verifies that
    DB PROTECTED states have corresponding active broker stops.

    Also writes a heartbeat (last_active_at) to orb_sessions every cycle so
    /live/worker-status can report true worker liveness rather than inferring
    phase from time-of-day alone.
    """
    sess = session if session is not None else _sess()
    _heartbeat_cycle = 0
    _sweep_task: asyncio.Task[None] | None = None
    sess.last_recon_at = datetime.now(UTC)
    while True:
        try:
            await asyncio.sleep(30)
            sess.last_recon_at = datetime.now(UTC)
            active_pids = [
                pid for pid, pos in list(sess.active_positions.items()) if not pos.is_terminal()
            ]
            # Write heartbeat every cycle (every 30s) while session is active
            _heartbeat_cycle += 1
            if sess.session_id and _heartbeat_cycle % 2 == 0:  # every 60s
                await _write_heartbeat(sess)
            # Absolute count (inc/dec alone drifts to 0 after a worker restart).
            orb_positions_open.set(
                sum(1 for p in sess.active_positions.values() if not p.is_terminal())
            )
            # Own task, never overlapping: confirming a cancel can take ~30 s per order and
            # must not stall stop restoration for every other position.
            if _heartbeat_cycle % 2 == 0 and (_sweep_task is None or _sweep_task.done()):
                from app.orb_entry import cancel_stale_entries  # noqa: PLC0415

                _sweep_task = asyncio.create_task(
                    _guarded_stale_sweep(cancel_stale_entries, executor, sess),
                    name="orb-stale-entry-sweep",
                )
            for pid in active_pids:
                await _reconcile_tick(pid, executor, sess)
                # Stagger positions: spread DB round-trips across the 30s cycle
                # to avoid N simultaneous sessions exhausting the connection pool.
                await asyncio.sleep(0.1)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("periodic_reconciliation_loop_error err=%s", exc, exc_info=True)


async def _release_recovering_without_order(
    pid: str, pos: ORBPosition, executor: Executor, sess: ORBSessionState
) -> None:
    """A zero-share RECOVERING position whose entry never reached the broker (timeout
    before the POST landed) would otherwise hold its slot and reservation all day.
    Release it only when the broker confirms no order exists for its client_order_id."""
    try:
        entry_os = await executor.get_order_state(pid)
    except Exception as exc:
        logger.warning("recovering_entry_lookup_failed pid=%s err=%s", pid[:8], exc, exc_info=True)
        return
    if entry_os is not None:
        return  # the order exists: reconcile_position adopts it
    async with _sessions.begin() as db:
        await db.execute(
            text("""UPDATE orb_positions SET state='CANCELED', closed_at=now()
                    WHERE id=:pid AND state='RECOVERING'
                      AND coalesce(actual_quantity, 0) = 0"""),
            {"pid": pid},
        )
        await db.execute(
            text("""UPDATE orb_reservations SET state='RELEASED', released_at=now()
                    WHERE position_id=:pid AND state!='RELEASED'"""),
            {"pid": pid},
        )
    if not pos.is_terminal():
        pos.transition(ORBPositionState.CANCELED)
    logger.warning("recovering_released_no_broker_order pid=%s symbol=%s", pid[:8], pos.symbol)


async def _resolve_exit_quantity(
    sym: str,
    broker_order_id: str | None,
    db_actual_qty: int,
    executor: Executor,
) -> int:
    """Return the best available quantity to exit, trying three sources in order.

    1. db_actual_qty (from orb_positions.actual_quantity — set on fill)
    2. filled_qty from the entry order state at the broker
    3. current broker holding via get_symbol_holding

    Returns 0 if quantity cannot be determined — caller should skip the exit.
    """
    qty = db_actual_qty
    if not qty or qty <= 0:
        if broker_order_id:
            try:
                os = await executor.get_order_state_by_broker_id(broker_order_id)
                if os:
                    qty = os.filled_qty
            except Exception as exc:
                logger.debug("order_state_lookup_failed broker_id=%s err=%s", broker_order_id[:8], exc, exc_info=True)
    if not qty or qty <= 0:
        try:
            held = await executor.get_symbol_holding(sym)
            if held is not None:
                qty = held
        except Exception as exc:
            logger.warning("eod_holding_check_failed symbol=%s err=%s — using DB qty", sym, exc, exc_info=True)
    return qty or 0


async def _eod_cancel_target_order(position_id: str, sym: str, executor: Executor) -> None:
    """Cancel any active profit-target order for the position.

    Must run before cancelling the stop so Alpaca does not reject the
    subsequent market EXIT as over-selling the position.
    """
    try:
        async with _sessions() as db:
            target_rows = (
                (
                    await db.execute(
                        text(
                            "SELECT id, payload FROM orb_commands WHERE position_id=:pid AND command_type='TARGET'"  # noqa: E501
                        ),
                        {"pid": position_id},
                    )
                )
                .mappings()
                .all()
            )
        for tr in target_rows:
            try:
                # Bracket target legs carry broker-assigned client IDs — look up by broker ID.
                raw = tr.get("payload")
                payload = raw if isinstance(raw, dict) else json.loads(raw or "{}")
                t_bid = payload.get("broker_order_id") or payload.get("broker_id")
                if t_bid:
                    t_state = await executor.get_order_state_by_broker_id(t_bid)
                else:
                    t_state = await executor.get_order_state(tr["id"])
                if t_state and t_state.status not in ORDER_TERMINAL_STATUSES:
                    cancelled = await executor.cancel_order(t_state.broker_order_id)
                    if cancelled:
                        logger.info("eod_target_cancelled symbol=%s", sym)
                    else:
                        logger.debug("eod_target_already_terminal symbol=%s", sym)
            except Exception as exc:
                logger.debug("eod_target_cancel_failed symbol=%s err=%s", sym, exc, exc_info=True)
    except Exception as exc:
        logger.debug("eod_target_cancel_error symbol=%s err=%s", sym, exc, exc_info=True)


async def _eod_cancel_stop_and_wait(
    position_id: str,
    sym: str,
    stop_order_id: str,
    executor: Executor,
    sess: ORBSessionState,
) -> bool:
    """Cancel the stop order and poll until it reaches a terminal state.

    Returns True if the stop FILLED (position already closed — skip market exit).
    Returns False if the stop was cancelled successfully or could not be confirmed.
    """
    try:
        # Follow replace chains: after a breakeven replace the stored id may be stale,
        # and cancelling a "replaced" order leaves the live stop holding the shares.
        from app.orb_stops import resolve_live_order_id  # noqa: PLC0415

        stop_order_id = await resolve_live_order_id(executor, stop_order_id)
        await executor.cancel_order(stop_order_id)
        for _ in range(15):
            await asyncio.sleep(2)
            st_os = await executor.get_order_state_by_broker_id(stop_order_id)
            if st_os is None:
                return False
            if st_os.status == "filled":
                asyncio.create_task(reconcile_position(position_id, executor, session=sess))
                return True
            if st_os.status in ORDER_DEAD_STATUSES:
                return False
            if st_os.status == "replaced":
                # A breakeven replace raced our cancel: the replacement now holds the
                # shares. Chase it and cancel that one, otherwise the market exit is
                # rejected for insufficient qty and the position survives the close.
                new_oid = await resolve_live_order_id(executor, stop_order_id)
                if new_oid != stop_order_id:
                    logger.warning(
                        "eod_stop_replaced_during_cancel symbol=%s old=%s new=%s — cancelling replacement",
                        sym, stop_order_id[:8], new_oid[:8],
                    )
                    stop_order_id = new_oid
                    await executor.cancel_order(stop_order_id)
                continue
            logger.debug("eod_stop_waiting symbol=%s status=%s", sym, st_os.status)
        # 30s elapsed — do one final check before proceeding with market exit.
        # If the stop filled in the gap, avoid submitting a competing sell.
        final_st = await executor.get_order_state_by_broker_id(stop_order_id)
        if final_st and final_st.status == "filled":
            asyncio.create_task(reconcile_position(position_id, executor, session=sess))
            return True
        logger.warning(
            "eod_stop_cancel_timeout symbol=%s — 30s elapsed, proceeding with market exit", sym
        )
    except Exception as exc:
        logger.warning("eod_stop_cancel_failed symbol=%s err=%s", sym, exc, exc_info=True)
    return False


async def _eod_submit_market_exit(
    position_id: str,
    sym: str,
    qty: int,
    executor: Executor,
    sess: ORBSessionState,
) -> None:
    """Persist and submit a deterministic market EXIT command for EOD liquidation.

    Idempotent: the client_order_id is deterministic per attempt, so a live exit is
    deduplicated by Alpaca on restart/retry, while a dead one (rejected, cancelled,
    expired) gets the next attempt id — a fixed id could never be re-submitted.
    """
    from app.orb_stops import usable_client_id  # noqa: PLC0415

    exit_id = await usable_client_id(f"exit:{position_id}", executor)
    try:
        async with _sessions.begin() as db:
            await db.execute(
                text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                        VALUES (:id, :pid, 'EXIT', :payload, now()) ON CONFLICT (id) DO NOTHING"""),
                dict(
                    id=exit_id,
                    pid=position_id,
                    payload=json.dumps({"symbol": sym, "qty": qty, "type": "market"}),
                ),
            )
            await db.execute(
                text(
                    "UPDATE orb_positions SET state='EXITING'"
                    " WHERE id=:pid AND state NOT IN ('EXITING','CLOSED')"
                ),
                {"pid": position_id},
            )
        await executor.submit_exit(ExitIntent(symbol=sym, quantity=qty, client_order_id=exit_id))
        if position_id in sess.active_positions:
            sess.active_positions[position_id].transition(ORBPositionState.EXITING)
        logger.info("eod_exit_submitted symbol=%s qty=%d", sym, qty)
    except Exception as exc:
        # The stop was already cancelled. Undo the EXITING mark and EOD ownership so
        # reconcile re-protects the shares with a stop now; the liquidation retry loops
        # (ensure_flat_before_close / flatten-until-flat) re-attempt the exit.
        logger.error("eod_exit_failed symbol=%s err=%s — restoring stop protection", sym, exc, exc_info=True)
        try:
            async with _sessions.begin() as db:
                await db.execute(
                    text("UPDATE orb_positions SET state='PROTECTED' "
                         "WHERE id=:pid AND state='EXITING'"),
                    {"pid": position_id},
                )
        except Exception as db_exc:
            logger.error("eod_exit_revert_failed symbol=%s err=%s", sym, db_exc, exc_info=True)
        mem = sess.active_positions.get(position_id)
        if mem is not None:
            mem.eod_exit_attempted = False
        asyncio.create_task(reconcile_position(position_id, executor, session=sess))


async def _eod_exit_one_position(
    position_id: str,
    sym: str,
    state: str,
    broker_order_id: str | None,
    stop_order_id: str | None,
    db_actual_qty: int,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Execute the 4-step EOD exit for a single filled/protected position.

    Steps:
      1. Cancel profit-target order (removes competing sell before touching stop)
      2. Cancel stop-loss order and wait for it to be terminal
      3. Verify broker still holds shares (stop may have filled during cancel)
      4. Submit market exit order (idempotent via deterministic client_order_id)

    Does not sell if the position was already closed by a stop fill.
    """
    sess = session if session is not None else _sess()

    qty = await _resolve_exit_quantity(sym, broker_order_id, db_actual_qty, executor)
    if not qty:
        # Last resort: use Alpaca's position-close API which resolves quantity atomically.
        # This handles the edge case where DB has no actual_quantity and the order state
        # API is unreachable, but the broker still holds shares.
        logger.warning(
            "eod_fallback_close symbol=%s reason=UNKNOWN_ACTUAL_QUANTITY state=%s"
            " — using broker position-close API",
            sym, state,
        )
        try:
            await executor.close_position(sym)
            logger.info("eod_fallback_close_submitted symbol=%s", sym)
        except Exception as exc:
            logger.error("eod_fallback_close_failed symbol=%s err=%s", sym, exc, exc_info=True)
        return

    # Mark EOD ownership FIRST — blocks reconcile_position from re-placing the stop
    if position_id in sess.active_positions:
        sess.active_positions[position_id].eod_exit_attempted = True

    await _eod_cancel_target_order(position_id, sym, executor)
    await asyncio.sleep(2)  # let Alpaca settle target cancel before touching stop

    if stop_order_id:
        stop_filled = await _eod_cancel_stop_and_wait(position_id, sym, stop_order_id, executor, sess)
        if stop_filled:
            return  # stop fill already closed the position

    # Step 3: verify broker holds shares
    try:
        held = await executor.get_symbol_holding(sym)
        if held is None or held <= 0:
            logger.info("eod_skip_exit symbol=%s — no broker position found", sym)
            return
        qty = min(qty, held)
    except Exception as exc:
        logger.warning(
            "eod_holding_check_failed symbol=%s err=%s — proceeding with DB qty", sym, exc,
            exc_info=True,
        )
    # Never sell more than this position still owns per its own fills (a prior partial
    # exit, or unrelated shares of the same symbol in the account).
    remaining = await strategy_remaining_shares(position_id, executor)
    if remaining is not None:
        if remaining <= 0:
            logger.info("eod_skip_exit symbol=%s — position already flat by its fills", sym)
            return
        qty = min(qty, remaining)

    await _eod_submit_market_exit(position_id, sym, qty, executor, sess)
