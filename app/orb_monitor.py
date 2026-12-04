"""ORB position monitoring — reconciliation, fill handling, stop protection, and EOD exit.

Single responsibility: everything that happens to a position AFTER the entry order
is submitted — fills, reconciliation, stop placement, breakeven, polling, EOD exit.

No circular imports. _emergency_close and _should_move_to_breakeven live here (their
canonical home) and are no longer forwarded from orb_worker.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import text

from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import (
    ExitIntent,
    ORBPositionState,
    ORBSessionState,
    StopIntent,
    TargetIntent,
)
from app.metrics import orb_fills, orb_positions_open, orb_reconcile_errors, orb_session_pnl
from app.orb_cleanup import _cancel_residual_order
from app.research import alt_orb

if TYPE_CHECKING:
    pass

logger = structlog.get_logger(__name__)


def _sess() -> ORBSessionState:
    """Return current session — imported from orb_worker at call time to avoid circular import."""
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


def _should_move_to_breakeven(
    avg_entry: Decimal,
    actual_stop: Decimal,
    bid: Decimal,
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
    one_r_target = avg_entry + risk_per_share
    return bid >= one_r_target, risk_per_share, one_r_target


async def _emergency_close(
    position_id: str,
    sym: str,
    qty: int,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Emergency market close when stop submission fails.

    Persists a deterministic EXIT command BEFORE posting to broker.
    Uses client_order_id to recover ambiguous submissions without duplicates.
    Routes through reconcile_position() after submission to verify closure.
    """
    sess = session if session is not None else _sess()
    exit_cmd_id = hashlib.sha256(f"emergency:{position_id}:{qty}".encode()).hexdigest()[:32]

    for attempt in range(3):
        await asyncio.sleep(2**attempt)
        try:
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
            await executor.submit_exit(
                ExitIntent(symbol=sym, quantity=qty, client_order_id=exit_cmd_id)
            )
            logger.warning("emergency_close_submitted symbol=%s attempt=%d", sym, attempt)
            asyncio.create_task(
                reconcile_position(position_id, executor, session=sess),
                name=f"emergency-reconcile-{position_id[:8]}",
            )
            return
        except Exception as exc:
            logger.error("emergency_close_failed symbol=%s attempt=%d err=%s", sym, attempt, exc)


async def _accumulate_fill_data(
    cmd_rows: list[Any],
    pos_row: Any,
    executor: Executor,
) -> tuple[int, Decimal, int, Decimal, bool, bool, str | None]:
    """Query broker for each order command and accumulate fill quantities.

    Returns (cum_buy_qty, cum_buy_cost, cum_sell_qty, cum_sell_proceeds,
             all_entries_terminal, has_active_stop, active_stop_broker_id).

    Pure accumulation — no DB writes. All broker queries use the client_order_id
    (command ID) as the primary lookup, with broker_order_id as a fallback for
    orders submitted before the client_order_id convention was established.
    """
    cum_buy_qty = 0
    cum_buy_cost = Decimal("0")
    cum_sell_qty = 0
    cum_sell_proceeds = Decimal("0")
    all_entries_terminal = True
    has_active_stop = False
    active_stop_broker_id: str | None = None

    for cmd in cmd_rows:
        payload = (
            cmd["payload"]
            if isinstance(cmd["payload"], dict)
            else json.loads(cmd["payload"] or "{}")
        )
        client_oid = cmd["id"]
        try:
            os = await executor.get_order_state(client_oid)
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
            if os is None:
                if cmd["command_type"] == "ENTRY":
                    all_entries_terminal = False
                continue
        except Exception as exc:
            logger.debug("reconcile_fetch_failed cmd=%s err=%s", client_oid[:8], exc)
            if cmd["command_type"] == "ENTRY":
                all_entries_terminal = False
            continue

        status = os.status
        filled = os.filled_qty
        avg_p = os.avg_price or Decimal("0")
        is_terminal = status in ("filled", "canceled", "expired", "rejected")
        ctype = cmd["command_type"]

        if ctype == "ENTRY":
            cum_buy_qty += filled
            if avg_p > 0:
                cum_buy_cost += avg_p * filled
            if not is_terminal:
                all_entries_terminal = False
        elif ctype in ("STOP", "EXIT", "EMERGENCY_EXIT", "TARGET"):
            cum_sell_qty += filled
            if avg_p > 0:
                cum_sell_proceeds += avg_p * filled
            if (
                not is_terminal
                and ctype != "TARGET"
                and status in ("new", "partially_filled", "accepted", "pending_new", "held")
            ):
                # "held" is the status Alpaca assigns to bracket stop/target legs
                # before the bracket entry order fills. Recognising it as active
                # prevents _place_or_restore_stop from firing in the narrow window
                # between entry fill and bracket leg activation (which caused 403 storms).
                has_active_stop = True
                active_stop_broker_id = os.broker_order_id

    return (
        cum_buy_qty,
        cum_buy_cost,
        cum_sell_qty,
        cum_sell_proceeds,
        all_entries_terminal,
        has_active_stop,
        active_stop_broker_id,
    )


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
                if os and os.status not in ("filled", "canceled", "expired", "rejected"):
                    cancelled = await executor.cancel_order(broker_id)
                    logger.info("residual_target_cancelled symbol=%s broker_id=%s ok=%s",
                                sym, broker_id[:8], cancelled)
            except Exception as exc:
                logger.debug("residual_target_cancel_failed symbol=%s err=%s", sym, exc)
    except Exception as exc:
        logger.debug("residual_target_lookup_failed pos=%s err=%s", position_id[:8], exc)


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
            text("""UPDATE orb_positions
                    SET state='CLOSED', actual_quantity=:qty, actual_avg_entry=:entry,
                        realized_pnl_usd=:pnl, closed_at=coalesce(closed_at, now())
                    WHERE id=:pid AND state NOT IN ('CLOSED')"""),
            dict(qty=cum_buy_qty, entry=str(avg_entry), pnl=str(pnl_gross), pid=position_id),
        )
        await db.execute(
            text("""UPDATE orb_reservations SET state='RELEASED', released_at=now()
                    WHERE position_id=:pid AND state!='RELEASED'"""),
            {"pid": position_id},
        )
    # Atomic check-and-set (no await between check and transition) — prevents
    # P&L double-counting when two concurrent reconcile_position tasks both see
    # remaining_shares==0 before either commits the CLOSED transition.
    was_first_close = False
    if position_id in active_positions and not active_positions[position_id].is_terminal():
        active_positions[position_id].transition(ORBPositionState.CLOSED)
        was_first_close = True
    if not was_first_close:
        logger.debug("position_close_duplicate pos=%s — skipping P&L accumulation", position_id[:8])
        return False
    logger.info("position_closed symbol=%s qty=%d pnl=%s", sym, cum_buy_qty, pnl_gross)
    orb_fills.labels(symbol=sym, fill_type="stop_or_target").inc()
    orb_positions_open.dec()
    stop_oid = pos_row.get("stop_order_id")
    if stop_oid:
        asyncio.create_task(
            _cancel_residual_order(stop_oid, sym, "stop", executor),
            name=f"cancel-residual-stop-{position_id[:8]}",
        )
    # Cancel any open TARGET limit sell so it cannot execute against a future position
    # (Alpaca OCA should handle this for bracket orders, but cancel explicitly as a safety net)
    asyncio.create_task(
        _cancel_residual_target(position_id, sym, executor),
        name=f"cancel-residual-target-{position_id[:8]}",
    )
    return True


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
        return None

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
    orb_positions_open.inc()
    logger.info("protection_placed symbol=%s qty=%d stop=%s broker_id=%s",
                sym, remaining_shares, actual_stop_price, broker_stop_id[:8])
    return broker_stop_id


async def _submit_profit_target(
    position_id: str,
    sym: str,
    remaining_shares: int,
    avg_entry: Decimal,
    actual_stop_price: Decimal,
    oca_group_id: str,
    executor: Executor,
) -> None:
    """Submit 2R profit-target limit sell alongside the protective stop. Non-fatal on failure."""
    target_r = alt_orb.RULE_MANIFEST["profit_target_r"][0]
    if not (actual_stop_price and avg_entry > actual_stop_price):
        return
    risk_per_share_val = avg_entry - actual_stop_price
    target_price = alt_orb.tick_round_down(avg_entry + target_r * risk_per_share_val)
    target_cmd_id = hashlib.sha256(f"target:{position_id}:{remaining_shares}".encode()).hexdigest()[:32]
    try:
        async with _sessions.begin() as db:
            await db.execute(
                text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                        VALUES (:id, :pid, 'TARGET', :payload, now()) ON CONFLICT (id) DO NOTHING"""),
                dict(id=target_cmd_id, pid=position_id,
                     payload=json.dumps({"symbol": sym, "qty": remaining_shares,
                                         "limit_price": str(target_price), "client_order_id": target_cmd_id})),
            )
        target_result = await executor.submit_target(
            TargetIntent(symbol=sym, quantity=remaining_shares, limit_price=target_price,
                         client_order_id=target_cmd_id, oca_group=oca_group_id)
        )
        logger.info("target_placed symbol=%s qty=%d target=%s broker_id=%s",
                    sym, remaining_shares, target_price,
                    target_result.broker_order_id[:8] if target_result.broker_order_id else "?")
    except Exception as target_exc:
        logger.warning("target_submit_failed symbol=%s err=%s — stop remains", sym, target_exc)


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
    _submit_stop_and_persist and target submission to _submit_profit_target.
    """
    sess = session if session is not None else _sess()
    if active_positions.get(position_id) and active_positions[position_id].eod_exit_attempted:
        logger.debug("reconcile_skip_protection pos=%s — eod_exit_attempted", position_id[:8])
        return
    if pos_row.get("state") == "EXITING":
        logger.debug("reconcile_skip_protection pos=%s — state=EXITING in DB", position_id[:8])
        return

    actual_stop_price: Decimal | None = None
    if pos_row.get("actual_stop_price"):
        actual_stop_price = Decimal(str(pos_row["actual_stop_price"]))
    elif pos_row.get("planned_stop_price"):
        actual_stop_price = Decimal(str(pos_row["planned_stop_price"]))

    # Verify broker actually holds shares before placing a stop — prevents 403 storm
    # when the bracket stop has already closed the position but the DB hasn't caught up yet.
    try:
        held = await executor.get_symbol_holding(sym)
        if held is not None and held <= 0:
            logger.warning(
                "protection_skip symbol=%s — broker holds 0 shares, position already flat", sym
            )
            return
    except Exception as exc:
        logger.debug("holding_check_failed symbol=%s err=%s — proceeding with stop", sym, exc)

    if not actual_stop_price or actual_stop_price <= 0:
        logger.error("cannot_protect symbol=%s no_valid_stop_price", sym)
        asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, executor, session=sess))
        return

    stop_cmd_id = hashlib.sha256(f"stop:{position_id}:{remaining_shares}".encode()).hexdigest()[:32]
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
        await _submit_profit_target(
            position_id=position_id, sym=sym, remaining_shares=remaining_shares,
            avg_entry=avg_entry, actual_stop_price=actual_stop_price,
            oca_group_id=oca_group_id, executor=executor,
        )
    except Exception as exc:
        logger.error("protection_failed symbol=%s err=%s", sym, exc)
        asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, executor, session=sess))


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
) -> None:
    """Update position quantity when an active stop already exists.

    Handles partial-fill accumulation and stop quantity mismatch (cancellation race).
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
        cancel_confirmed = False
        for _ in range(5):
            await asyncio.sleep(1)
            cs_os = await executor.get_order_state_by_broker_id(active_stop_broker_id)
            if cs_os is None or cs_os.status in ("canceled", "expired", "rejected", "filled"):
                cancel_confirmed = True
                break
        if not cancel_confirmed:
            logger.warning("stop_cancel_unconfirmed symbol=%s — skipping reissue", sym)
            return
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
            return
        new_stop_cid = hashlib.sha256(
            f"stop:{position_id}:{remaining_shares}".encode()
        ).hexdigest()[:32]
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
    except Exception as exc:
        logger.warning("stop_coverage_check_failed symbol=%s err=%s", sym, exc)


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

    if not pos_row:
        return

    sym = pos_row["symbol"]

    cum_buy_qty = 0
    cum_buy_cost = Decimal("0")
    cum_sell_qty = 0
    cum_sell_proceeds = Decimal("0")
    all_entries_terminal = True
    has_active_stop = False
    active_stop_broker_id: str | None = None

    (
        cum_buy_qty,
        cum_buy_cost,
        cum_sell_qty,
        cum_sell_proceeds,
        all_entries_terminal,
        has_active_stop,
        active_stop_broker_id,
    ) = await _accumulate_fill_data(list(cmd_rows), pos_row, executor)
    remaining_shares = max(0, cum_buy_qty - cum_sell_qty)
    avg_entry = (cum_buy_cost / cum_buy_qty) if cum_buy_qty > 0 else Decimal("0")
    avg_exit = (cum_sell_proceeds / cum_sell_qty) if cum_sell_qty > 0 else Decimal("0")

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
            sess.realized_pnl += pnl_gross
            orb_session_pnl.set(float(sess.realized_pnl))
            sess.session_stats["gross_pnl"] = sess.session_stats.get("gross_pnl", 0) + int(
                round(pnl_gross * 100)
            )
            logger.info(
                "session_pnl_update symbol=%s trade_pnl=%s cumulative=%s",
                sym,
                pnl_gross,
                sess.realized_pnl,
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
        )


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
            logger.warning("position_lookup_failed broker_id=%s err=%s", broker_order_id[:8], exc)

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
            logger.warning("position_lookup_failed broker_id=%s err=%s", broker_order_id[:8], exc)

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
                            )
                        elif status in ("canceled", "expired", "rejected"):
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
                            )

        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("order_poll_error err=%s", exc)
        await asyncio.sleep(5)


async def _check_and_move_breakeven(
    position_id: str,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Move the protective stop to breakeven (avg_entry) when unrealized profit >= 1R.

    Called periodically for PROTECTED positions. Never moves stop below entry.
    Uses bid price as a conservative unrealized P&L estimate.
    Fail-safe: any error is logged and ignored — the existing stop remains unchanged.
    """
    sess = session if session is not None else _sess()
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
        except Exception as exc:
            logger.debug(
                "trailing_stop_quote_failed symbol=%s err=%s — leaving stop as-is", sym, exc
            )
            return

        should_move, risk_per_share, one_r_target = _should_move_to_breakeven(
            avg_entry, actual_stop, bid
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

        # Submit new breakeven stop BEFORE cancelling the old one — avoids the
        # unprotected window that caused 403 storms when cancel succeeded but
        # resubmit failed (position exposed with no stop for the rest of session).
        be_cmd_id = hashlib.sha256(f"be:{position_id}:{actual_qty}".encode()).hexdigest()[:32]
        try:
            be_result = await executor.submit_stop(
                StopIntent(
                    symbol=sym, quantity=actual_qty, stop_price=avg_entry, client_order_id=be_cmd_id
                )
            )
            async with _sessions.begin() as db:
                await db.execute(
                    text("""UPDATE orb_positions
                            SET actual_stop_price=:stop, stop_order_id=:soid
                            WHERE id=:pid"""),
                    dict(stop=str(avg_entry), soid=be_result.broker_order_id, pid=position_id),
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
                                "stop_price": str(avg_entry),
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
                float(avg_entry),
                actual_qty,
                be_result.broker_order_id[:8] if be_result.broker_order_id else "?",
            )
            # Cancel old stop only after new one is confirmed placed — avoids
            # the unprotected window if cancel succeeded but resubmit failed.
            try:
                await executor.cancel_order(stop_oid)
                logger.info("breakeven_old_stop_cancelled symbol=%s broker_id=%s", sym, stop_oid[:8])
            except Exception as cancel_exc:
                logger.warning(
                    "breakeven_old_stop_cancel_failed symbol=%s err=%s — both stops may be live",
                    sym, cancel_exc,
                )
        except Exception as exc:
            logger.error("breakeven_resubmit_failed symbol=%s err=%s — original stop unchanged", sym, exc)

    except Exception as exc:
        logger.debug("breakeven_check_error pos=%s err=%s", position_id[:8], exc)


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
    while True:
        try:
            await asyncio.sleep(30)
            active_pids = [
                pid for pid, pos in list(sess.active_positions.items()) if not pos.is_terminal()
            ]
            # Write heartbeat every cycle (every 30s) while session is active
            _heartbeat_cycle += 1
            if sess.session_id and _heartbeat_cycle % 2 == 0:  # every 60s
                try:
                    async with _sessions.begin() as db:
                        await db.execute(
                            text("UPDATE orb_sessions SET last_active_at=now() WHERE id=:sid"),
                            {"sid": sess.session_id},
                        )
                except Exception as exc:
                    logger.debug("heartbeat_write_failed err=%s", exc)
            for pid in active_pids:
                try:
                    await reconcile_position(pid, executor, session=sess)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("periodic_reconcile_error pid=%s err=%s", pid[:8], exc)
                    orb_reconcile_errors.inc()
                # Breakeven check: move stop to entry price after 1R profit
                _pos_check = sess.active_positions.get(pid)
                if _pos_check and _pos_check.state == ORBPositionState.PROTECTED:
                    try:
                        await _check_and_move_breakeven(pid, executor, session=sess)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("breakeven_check_failed pid=%s err=%s", pid[:8], exc)

                # RECOVERING watchdog: alert if position stuck in RECOVERING > 2 minutes
                pos = sess.active_positions.get(pid)
                if pos and pos.state == ORBPositionState.RECOVERING:
                    recovering_since = pos.recovering_since
                    if recovering_since is None:
                        sess.active_positions[pid].recovering_since = datetime.now(UTC)
                    elif (datetime.now(UTC) - recovering_since).total_seconds() > 120:
                        logger.error(
                            "recovering_watchdog_alert pid=%s symbol=%s — RECOVERING for >2min,"
                            " no stop placed, manual check required",
                            pid[:8],
                            pos.symbol,
                        )
                        orb_reconcile_errors.inc()

                # Stagger positions: spread DB round-trips across the 30s cycle
                # to avoid N simultaneous sessions exhausting the connection pool.
                await asyncio.sleep(0.1)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("periodic_reconciliation_loop_error err=%s", exc)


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
    # Determine exit quantity
    qty: int = db_actual_qty
    if not qty or qty <= 0:
        broker_id = broker_order_id
        if broker_id:
            try:
                os = await executor.get_order_state_by_broker_id(broker_id)
                if os:
                    qty = os.filled_qty
            except Exception as exc:
                logger.debug("order_state_lookup_failed broker_id=%s err=%s", broker_id[:8], exc)
    if not qty or qty <= 0:
        try:
            held = await executor.get_symbol_holding(sym)
            if held is not None:
                qty = held
        except Exception as exc:
            logger.warning("eod_holding_check_failed symbol=%s err=%s — using DB qty", sym, exc)
    if not qty or qty <= 0:
        logger.warning("eod_skip symbol=%s reason=UNKNOWN_ACTUAL_QUANTITY state=%s", sym, state)
        return

    # Mark EOD ownership FIRST to block reconcile_position from re-placing the stop
    if position_id in sess.active_positions:
        sess.active_positions[position_id].eod_exit_attempted = True

    # Step 1: cancel TARGET first
    try:
        async with _sessions() as db:
            target_rows = (
                (
                    await db.execute(
                        text(
                            "SELECT id FROM orb_commands WHERE position_id=:pid AND command_type='TARGET'"  # noqa: E501
                        ),
                        {"pid": position_id},
                    )
                )
                .mappings()
                .all()
            )
        for tr in target_rows:
            try:
                t_state = await executor.get_order_state(tr["id"])
                if t_state and t_state.status not in ("canceled", "expired", "rejected", "filled"):
                    cancelled = await executor.cancel_order(t_state.broker_order_id)
                    if cancelled:
                        logger.info("eod_target_cancelled symbol=%s", sym)
                    else:
                        logger.debug("eod_target_already_terminal symbol=%s", sym)
            except Exception as exc:
                logger.debug("eod_target_cancel_failed symbol=%s err=%s", sym, exc)
    except Exception as exc:
        logger.debug("eod_target_cancel_error symbol=%s err=%s", sym, exc)

    await asyncio.sleep(2)  # let Alpaca settle target cancel before touching stop

    # Step 2: cancel stop, wait up to 30s for terminal state
    if stop_order_id:
        try:
            await executor.cancel_order(stop_order_id)
            for _ in range(15):
                await asyncio.sleep(2)
                st_os = await executor.get_order_state_by_broker_id(stop_order_id)
                if st_os is None:
                    break
                if st_os.status == "filled":
                    asyncio.create_task(reconcile_position(position_id, executor, session=sess))
                    qty = 0
                    break
                if st_os.status in ("canceled", "expired", "rejected"):
                    break
                logger.debug("eod_stop_waiting symbol=%s status=%s", sym, st_os.status)
        except Exception as exc:
            logger.warning("eod_stop_cancel_failed symbol=%s err=%s", sym, exc)

    if not qty or qty <= 0:
        return  # stop filled the position

    # Step 3: verify broker holds shares
    try:
        held = await executor.get_symbol_holding(sym)
        if held is None or held <= 0:
            logger.info("eod_skip_exit symbol=%s — no broker position found", sym)
            return
        qty = min(qty, held)
    except Exception as exc:
        logger.warning(
            "eod_holding_check_failed symbol=%s err=%s — proceeding with DB qty", sym, exc
        )

    # Step 4: submit market exit (idempotent)
    exit_id = hashlib.sha256(f"exit:{position_id}".encode()).hexdigest()[:32]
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
        logger.error("eod_exit_failed symbol=%s err=%s", sym, exc)
