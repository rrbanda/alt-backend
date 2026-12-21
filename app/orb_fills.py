"""ORB fill event handling — fill accumulation, position close, and terminal event dispatch.

Extracted from orb_monitor.py. Handles all fill and terminal events from the broker:
accumulating cumulative buy/sell quantities, closing positions with P&L accounting,
cancelling residual orders, and routing fill/terminal events to reconcile_position.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text

from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import ORBPositionState, ORBSessionState, OrderState
from app.metrics import orb_fills, orb_positions_open
from app.orb_cleanup import _cancel_residual_order
from app.orb_utilities import (
    ORDER_TERMINAL_STATUSES,
    ORDER_WORKING_STATUSES,
    release_reservation,
)

logger = structlog.get_logger(__name__)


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


@dataclass
class _FillAccumulator:
    """Running totals for ``_accumulate_fill_data`` (one per reconcile pass)."""

    cum_buy_qty: int = 0
    cum_buy_cost: Decimal = Decimal("0")
    cum_sell_qty: int = 0
    cum_sell_proceeds: Decimal = Decimal("0")
    all_entries_terminal: bool = True
    has_active_stop: bool = False
    active_stop_broker_id: str | None = None
    # Several command rows can resolve to the same broker order (e.g. the original OTO
    # stop row follows replaced_by to the breakeven replacement, which also has its own
    # row). Fills must be counted once per broker order or sold qty is double-counted.
    counted_broker_ids: set[str] = field(default_factory=set)

    def mark_unknown(self, ctype: str) -> None:
        """Order state could not be read: assume the conservative outcome."""
        if ctype == "ENTRY":
            self.all_entries_terminal = False
        elif ctype in ("STOP", "EXIT"):
            # Lookup error (e.g. 403 rate-limit on order GET) — cannot determine stop
            # status. Assume active to prevent duplicate stop placement; the next
            # periodic reconcile will confirm once the API recovers.
            self.has_active_stop = True

    def as_tuple(self) -> tuple[int, Decimal, int, Decimal, bool, bool, str | None]:
        return (
            self.cum_buy_qty,
            self.cum_buy_cost,
            self.cum_sell_qty,
            self.cum_sell_proceeds,
            self.all_entries_terminal,
            self.has_active_stop,
            self.active_stop_broker_id,
        )


def _command_payload(cmd: Any) -> dict[str, Any]:
    payload: dict[str, Any] = (
        cmd["payload"] if isinstance(cmd["payload"], dict) else json.loads(cmd["payload"] or "{}")
    )
    return payload


async def _lookup_command_order(
    cmd: Any, payload: dict[str, Any], pos_row: Any, executor: Executor
) -> OrderState | None:
    """Order state for a command: by client_order_id, then by a recorded broker id."""
    os = await executor.get_order_state(cmd["id"])
    if os is None:
        # Fallback chain: try broker_order_id from various sources.
        # Bracket stop/target commands record their broker ID as payload["broker_id"]
        # (not "broker_order_id") — check both keys to avoid a false None.
        broker_oid = (
            payload.get("broker_order_id")  # standard key for all orb_commands
            or payload.get("broker_id")  # legacy key — kept for forward compat
            or (pos_row["broker_order_id"] if cmd["command_type"] == "ENTRY" else None)
            or (pos_row["stop_order_id"] if cmd["command_type"] not in ("ENTRY", "TARGET") else None)
        )
        if broker_oid:
            os = await executor.get_order_state_by_broker_id(broker_oid)
    return os


def _note_order_not_found(
    acc: _FillAccumulator, cmd: Any, payload: dict[str, Any], client_oid: str
) -> None:
    if cmd["command_type"] == "ENTRY":
        acc.all_entries_terminal = False
    elif cmd["command_type"] in ("STOP", "EXIT"):
        _diag_bid = payload.get("broker_order_id", "?")
        logger.info(
            "reconcile_stop_not_found cmd=%s broker_oid=%s — stop may have been"
            " replaced or canceled by bracket activation",
            client_oid[:8], _diag_bid[:8] if _diag_bid else "?",
        )


def _apply_order_state(
    acc: _FillAccumulator,
    ctype: str,
    os: OrderState,
    client_oid: str,
    sell_fills_by_type: dict[str, int] | None,
) -> None:
    """Fold one broker order (one hop of a replace chain) into the totals."""
    status = os.status
    filled = os.filled_qty
    avg_p = os.avg_price or Decimal("0")
    is_terminal = status in ORDER_TERMINAL_STATUSES

    # Key by side + broker id: buys and sells are separate orders, so only
    # duplicate rows on the same side are collapsed.
    dedup_key = f"{'buy' if ctype == 'ENTRY' else 'sell'}:{os.broker_order_id}"
    first_visit = not os.broker_order_id or dedup_key not in acc.counted_broker_ids
    if os.broker_order_id:
        acc.counted_broker_ids.add(dedup_key)
    if ctype == "ENTRY":
        if first_visit:
            acc.cum_buy_qty += filled
            if avg_p > 0:
                acc.cum_buy_cost += avg_p * filled
        if not is_terminal:
            acc.all_entries_terminal = False
    elif ctype in ("STOP", "EXIT", "EMERGENCY_EXIT", "TARGET"):
        if first_visit:
            acc.cum_sell_qty += filled
            if avg_p > 0:
                acc.cum_sell_proceeds += avg_p * filled
            if sell_fills_by_type is not None and filled:
                sell_fills_by_type[ctype] = sell_fills_by_type.get(ctype, 0) + filled
        # ORDER_WORKING_STATUSES includes "held" and "pending_replace" (CLAUDE.md invariant).
        if ctype != "TARGET" and status in ORDER_WORKING_STATUSES:
            # "held" is the status Alpaca assigns to bracket stop/target legs
            # before the bracket entry order fills. Recognising it as active
            # prevents _place_or_restore_stop from firing in the narrow window
            # between entry fill and bracket leg activation (which caused 403 storms).
            if status == "suspended":
                logger.warning(
                    "stop_suspended cmd=%s broker_id=%s — counted as active, not re-placed",
                    client_oid[:8], os.broker_order_id[:8],
                )
            acc.has_active_stop = True
            acc.active_stop_broker_id = os.broker_order_id


async def _accumulate_order_chain(
    acc: _FillAccumulator,
    ctype: str,
    os: OrderState,
    client_oid: str,
    executor: Executor,
    sell_fills_by_type: dict[str, int] | None,
) -> None:
    """Follow replace chains: the original keeps its own fills, the replacement carries
    the remaining quantity and may still be working."""
    hops = 0
    while True:
        _apply_order_state(acc, ctype, os, client_oid, sell_fills_by_type)
        if os.status != "replaced" or not os.replaced_by or hops >= 3:
            break
        hops += 1
        try:
            nxt = await executor.get_order_state_by_broker_id(os.replaced_by)
        except Exception as exc:
            logger.debug(
                "replacement_fetch_failed cmd=%s err=%s", client_oid[:8], exc, exc_info=True
            )
            acc.mark_unknown(ctype)
            break
        if nxt is None:
            break
        os = nxt


async def _accumulate_fill_data(
    cmd_rows: list[Any],
    pos_row: Any,
    executor: Executor,
    sell_fills_by_type: dict[str, int] | None = None,
) -> tuple[int, Decimal, int, Decimal, bool, bool, str | None]:
    """Query broker for each order command and accumulate fill quantities.

    Returns (cum_buy_qty, cum_buy_cost, cum_sell_qty, cum_sell_proceeds,
             all_entries_terminal, has_active_stop, active_stop_broker_id).

    If ``sell_fills_by_type`` is given it is filled in place with the sold quantity per
    command type (STOP / EXIT / EMERGENCY_EXIT / TARGET), counted once per broker order
    like ``cum_sell_qty``; ``classify_exit`` turns it into the position's exit reason.

    Pure accumulation — no DB writes. All broker queries use the client_order_id
    (command ID) as the primary lookup, with broker_order_id as a fallback for
    orders submitted before the client_order_id convention was established.
    """
    acc = _FillAccumulator()
    for cmd in cmd_rows:
        payload = _command_payload(cmd)
        client_oid = cmd["id"]
        try:
            os = await _lookup_command_order(cmd, payload, pos_row, executor)
            if os is None:
                _note_order_not_found(acc, cmd, payload, client_oid)
                continue
        except Exception as exc:
            logger.debug("reconcile_fetch_failed cmd=%s err=%s", client_oid[:8], exc, exc_info=True)
            acc.mark_unknown(cmd["command_type"])
            continue
        await _accumulate_order_chain(
            acc, cmd["command_type"], os, client_oid, executor, sell_fills_by_type
        )
    return acc.as_tuple()


async def _cancel_residual_target(
    position_id: str,
    sym: str,
    executor: Executor,
) -> None:
    """Cancel any open TARGET limit sell order for a closed position.

    Queries orb_commands for TARGET entries so we always have the broker ID
    even if the position row doesn't expose a target_order_id column.
    Non-fatal — Alpaca OCA should already cancel bracket target legs, but
    this is an explicit safety net to prevent a dangling sell creating a short.
    """
    try:
        async with _sessions() as db:
            rows = (
                (
                    await db.execute(
                        text(
                            "SELECT payload FROM orb_commands"
                            " WHERE position_id=:pid AND command_type='TARGET'"
                        ),
                        {"pid": position_id},
                    )
                )
                .mappings()
                .all()
            )
        for row in rows:
            payload = row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"] or "{}")
            broker_id = payload.get("broker_order_id") or payload.get("broker_id")
            if not broker_id:
                continue
            try:
                os = await executor.get_order_state_by_broker_id(broker_id)
                if os and os.status not in ORDER_TERMINAL_STATUSES:
                    cancelled = await executor.cancel_order(broker_id)
                    logger.info("residual_target_cancelled symbol=%s broker_id=%s ok=%s",
                                sym, broker_id[:8], cancelled)
            except Exception as exc:
                logger.debug("residual_target_cancel_failed symbol=%s err=%s", sym, exc, exc_info=True)
    except Exception as exc:
        logger.debug(
            "residual_target_lookup_failed pos=%s err=%s", position_id[:8], exc, exc_info=True
        )


def _emit_exit(position_id: str, sym: str, qty: int, avg_entry: Decimal, pnl: Decimal,
               pos_row: Any) -> None:
    """exit.filled desk event: realised P&L and R on the risk actually taken."""
    from app.desk_events import emit as desk_emit  # noqa: PLC0415

    r_multiple = None
    try:
        stop = Decimal(str(pos_row.get("planned_stop_price")))
        risk = (avg_entry - stop) * qty
        r_multiple = (pnl / risk).quantize(Decimal("0.01")) if qty and risk > 0 else None
    except Exception:  # noqa: BLE001 — narration only; R is optional in the event
        r_multiple = None
    desk_emit("exit.filled", None, position_id=position_id, symbol=sym, quantity=qty,
              avg_entry=avg_entry, realized_pnl=pnl, r_multiple=r_multiple,
              outcome="CANCELED" if qty == 0 else "CLOSED")


async def _process_position_close(
    position_id: str,
    sym: str,
    cum_buy_qty: int,
    avg_entry: Decimal,
    pnl_gross: Decimal,
    pos_row: Any,
    active_positions: dict[str, Any],
    executor: Executor,
) -> bool:
    """Handle the case where all shares are sold (remaining_shares == 0).

    Updates DB to CLOSED, releases reservations, updates in-memory state,
    and fires cancel tasks for any residual stop/target orders.

    Returns True if this call performed the first CLOSED transition (caller
    should accumulate P&L). Returns False if the position was already terminal
    (concurrent reconcile_position call beat us — skip P&L accumulation to
    prevent double-counting).

    The is_terminal() check and transition() are executed without an intervening
    await, making the check-and-set atomic at the asyncio cooperative level.
    """
    async with _sessions.begin() as db:
        await db.execute(
            # An entry that never filled (qty 0) is CANCELED, not a $0 CLOSED trade (same
            # rule as orb_cleanup's orphan close). Never overwrite a terminal state: a
            # CANCELED/REJECTED row must not be rewritten as CLOSED.
            text("""UPDATE orb_positions
                    SET state = CASE WHEN :qty = 0 THEN 'CANCELED' ELSE 'CLOSED' END,
                        actual_quantity=:qty, actual_avg_entry=:entry,
                        realized_pnl_usd = CASE WHEN :qty = 0 THEN NULL
                                                ELSE CAST(:pnl AS numeric) END,
                        -- risk actually taken: real fill and filled quantity vs the initial
                        -- stop (planned_risk_usd assumed the planned price and full quantity)
                        actual_risk_usd = CASE WHEN :qty = 0 THEN NULL ELSE
                            GREATEST(CAST(:entry AS numeric) - planned_stop_price, 0) * :qty END,
                        closed_at=coalesce(closed_at, now())
                    WHERE id=:pid AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
            dict(qty=cum_buy_qty, entry=str(avg_entry), pnl=str(pnl_gross), pid=position_id),
        )
        await release_reservation(db, position_id)
    # Atomic check-and-set (no await between check and transition) — prevents
    # P&L double-counting when two concurrent reconcile_position tasks both see
    # remaining_shares==0 before either commits the CLOSED transition.
    was_first_close = False
    if position_id in active_positions and not active_positions[position_id].is_terminal():
        active_positions[position_id].transition(
            ORBPositionState.CANCELED if cum_buy_qty == 0 else ORBPositionState.CLOSED
        )
        was_first_close = True
    # The position is flat: cancel any surviving stop/target on EVERY close path (also when
    # this process does not track the position, e.g. after a restart). A live stop on a
    # flat position opens a short when it triggers. Cancels are idempotent.
    stop_oid = pos_row.get("stop_order_id")
    if stop_oid:
        asyncio.create_task(
            _cancel_residual_order(stop_oid, sym, "stop", executor),
            name=f"cancel-residual-stop-{position_id[:8]}",
        )
    asyncio.create_task(
        _cancel_residual_target(position_id, sym, executor),
        name=f"cancel-residual-target-{position_id[:8]}",
    )
    if not was_first_close:
        logger.debug("position_close_duplicate pos=%s — skipping P&L accumulation", position_id[:8])
        return False
    logger.info("position_closed symbol=%s qty=%d pnl=%s", sym, cum_buy_qty, pnl_gross)
    _emit_exit(position_id, sym, cum_buy_qty, avg_entry, pnl_gross, pos_row)
    orb_fills.labels(symbol=sym, fill_type="stop_or_target").inc()
    orb_positions_open.dec()
    return True


async def handle_fill(
    fill_event: dict[str, Any],
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Route a broker fill/partial_fill event to reconcile_position().

    Does NOT short-circuit for PROTECTED state — a PROTECTED position can receive
    additional entry fills (e.g., 40 filled → stop placed for 40 → 60 more fill).
    reconcile_position() accumulates cumulative quantities and handles all cases.
    Stop fills are also routed here (broker_order_id matches stop_order_id).
    """
    sess = session if session is not None else _sess()
    broker_order_id = fill_event.get("order", {}).get("id", "")
    if not broker_order_id:
        return

    # Deduplicate fill events: WebSocket reconnects can replay fills already processed.
    # Without this, a replayed fill triggers reconcile_position again, which may
    # double-count P&L or place duplicate stop/target orders.
    _fill_key = f"{broker_order_id}:{fill_event.get('qty', '')}:{fill_event.get('price', '')}"
    if _fill_key in sess.processed_fill_ids:
        logger.debug("fill_deduplicated broker_id=%s — already processed", broker_order_id[:8])
        return
    sess.processed_fill_ids.add(_fill_key)

    # Identify position by entry order id OR stop order id
    position_id: str | None = None
    for pid, pos in sess.active_positions.items():
        if pos.broker_order_id == broker_order_id or pos.stop_order_id == broker_order_id:
            position_id = pid
            break

    if not position_id:
        try:
            async with _sessions() as db:
                position_id = await db.scalar(
                    text("""SELECT id FROM orb_positions
                            WHERE broker_order_id=:oid OR stop_order_id=:oid LIMIT 1"""),
                    {"oid": broker_order_id},
                )
        except Exception as exc:
            logger.warning(
                "position_lookup_failed broker_id=%s err=%s", broker_order_id[:8], exc,
                exc_info=True,
            )

    if not position_id:
        # Unknown order — reconcile all active positions to find it
        logger.debug(
            "fill_unknown broker_id=%s — reconciling all active",
            broker_order_id[:8] if broker_order_id else "?",
        )
        for pid in list(sess.active_positions.keys()):
            if not sess.active_positions[pid].is_terminal():
                asyncio.create_task(
                    reconcile_position(pid, executor, session=sess), name=f"reconcile-{pid[:8]}"
                )
        return

    asyncio.create_task(
        reconcile_position(position_id, executor, session=sess), name=f"reconcile-{position_id[:8]}"
    )


async def _handle_order_terminal(
    broker_order_id: str,
    event: str,
    executor: Executor | None = None,
    session: ORBSessionState | None = None,
) -> None:
    """Route a terminal order event through reconcile_position().

    Does NOT make direct state transitions — a 'canceled' event may still have
    partial fills that require protection. reconcile_position() fetches the
    authoritative cumulative state from the broker before deciding action.
    """
    sess = session if session is not None else _sess()
    # Find the position this order belongs to
    position_id = None
    for pid, pos in list(sess.active_positions.items()):
        if pos.broker_order_id == broker_order_id or pos.stop_order_id == broker_order_id:
            position_id = pid
            break

    if not position_id:
        try:
            async with _sessions() as db:
                position_id = await db.scalar(
                    text(
                        "SELECT id FROM orb_positions WHERE broker_order_id=:oid OR stop_order_id=:oid LIMIT 1"  # noqa: E501
                    ),
                    {"oid": broker_order_id},
                )
        except Exception as exc:
            logger.warning(
                "position_lookup_failed broker_id=%s err=%s", broker_order_id[:8], exc,
                exc_info=True,
            )

    if position_id and executor:
        asyncio.create_task(
            reconcile_position(position_id, executor, session=sess),
            name=f"terminal-reconcile-{position_id[:8]}",
        )
    else:
        logger.debug(
            "order_terminal_unrouted broker_id=%s event=%s",
            broker_order_id[:8] if broker_order_id else "?",
            event,
        )
