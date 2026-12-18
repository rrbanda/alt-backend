"""ORB session cleanup — close residual and orphan positions from prior sessions.

Extracted from orb_worker.py. These functions run once at session startup to
ensure no position leaks accumulate across days. No session state dependency.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import date, timedelta
from typing import Any

import structlog
from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import ExitIntent

logger = structlog.get_logger(__name__)


async def _cancel_residual_order(
    broker_order_id: str, sym: str, label: str, executor: Executor
) -> None:
    """Best-effort cancel of a residual STOP or TARGET order after position closes.

    DAY orders expire at EOD anyway; this eagerly frees buying power.
    Failure is logged but never propagated — position is already CLOSED.
    """
    try:
        await asyncio.sleep(1)  # give broker a moment after the closing fill settles
        # After a breakeven replace the stored id can be the replaced (dead) order; cancel
        # the live replacement, or a stop survives on a flat position and opens a short.
        from app.orb_stops import resolve_live_order_id  # noqa: PLC0415

        broker_order_id = await resolve_live_order_id(executor, broker_order_id)
        cancelled = await executor.cancel_order(broker_order_id)
        if cancelled:
            logger.info(
                "residual_%s_cancelled symbol=%s broker_id=%s", label, sym, broker_order_id[:8]
            )
        else:
            logger.debug(
                "residual_%s_already_terminal symbol=%s broker_id=%s",
                label,
                sym,
                broker_order_id[:8],
            )
    except Exception as exc:
        logger.debug("residual_%s_cancel_failed symbol=%s err=%s", label, sym, exc, exc_info=True)


_TERMINAL_ORDER_STATUSES = ("canceled", "expired", "rejected", "filled", "replaced")


def _payload_broker_id(cmd: Any) -> str | None:
    """Broker order id recorded in an orb_commands payload (both historical keys)."""
    raw = cmd.get("payload") if hasattr(cmd, "get") else None
    if raw is None:
        return None
    try:
        payload = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload.get("broker_order_id") or payload.get("broker_id") or None


async def _cancel_residual_stop_and_target(
    sym: str,
    sell_cmds: list[Any],
    executor: Executor,
    stop_order_id: str | None = None,
) -> None:
    """Cancel any open STOP and TARGET orders for a residual position.

    Must complete before submitting the market EXIT to avoid Alpaca rejecting
    it as over-selling. Best-effort: individual cancel failures are logged
    and ignored since the position must be closed regardless.

    Bracket (OTO/OCO) stop and target legs carry broker-assigned client ids, so a
    lookup by our command id alone misses them. Broker ids are therefore taken from
    the position's stop_order_id and each command's payload broker_order_id, followed
    through replace chains with resolve_live_order_id (as the EOD path does), and only
    then is our client id used as a fallback.
    """
    from app.orb_stops import resolve_live_order_id  # noqa: PLC0415

    targets: list[tuple[str, str]] = []  # (label, broker id)
    if stop_order_id:
        targets.append(("stop", stop_order_id))
    for cmd in sell_cmds:
        label = str(cmd["command_type"]).lower()
        bid = _payload_broker_id(cmd)
        if not bid:
            try:
                st = await executor.get_order_state(cmd["id"])
                bid = st.broker_order_id if st is not None else None
            except Exception as exc:  # noqa: BLE001 — best-effort id lookup; order skipped if unknown
                logger.debug(
                    "residual_cancel_lookup_failed symbol=%s type=%s err=%s",
                    sym, cmd["command_type"], exc,
                )
        if bid:
            targets.append((label, bid))

    seen: set[str] = set()
    for label, bid in targets:
        try:
            live = await resolve_live_order_id(executor, bid)
            if live in seen:
                continue
            seen.add(live)
            st = await executor.get_order_state_by_broker_id(live)
            if st is None or st.status in _TERMINAL_ORDER_STATUSES:
                continue
            cancelled = await executor.cancel_order(live)
            if cancelled:
                logger.info("residual_cancel_%s symbol=%s broker_id=%s", label, sym, live[:8])
            else:
                logger.warning(
                    "residual_cancel_returned_false %s symbol=%s broker_id=%s",
                    label, sym, live[:8],
                )
        except Exception as exc:
            logger.debug("residual_cancel_failed symbol=%s type=%s err=%s", sym, label, exc,
                         exc_info=True)
    if targets:
        await asyncio.sleep(2)


async def _submit_residual_exit(
    position_id: str,
    sym: str,
    qty: int,
    session_date: Any,
    existing_exit: str | None,
    executor: Executor,
) -> None:
    """Persist and submit a market EXIT command for a residual prior-session position.

    Continues the position's exit id chain (same ids as the EOD exit): a still-live
    prior exit is deduplicated by Alpaca, a dead one (e.g. rejected at EOD) gets the next
    attempt id. Re-using a dead id made the residual close fail every day.
    """
    from app.orb_stops import usable_client_id  # noqa: PLC0415

    del existing_exit  # superseded by the exit id chain
    exit_id = await usable_client_id(f"exit:{position_id}", executor)
    try:
        async with _sessions.begin() as db:
            await db.execute(
                text("""
                    INSERT INTO orb_commands
                        (id, position_id, command_type, payload, submitted_at)
                    VALUES (:id, :pid, 'EXIT', :payload, now())
                    ON CONFLICT (id) DO NOTHING"""),
                dict(
                    id=exit_id,
                    pid=position_id,
                    payload=json.dumps(
                        {"symbol": sym, "qty": qty, "type": "market", "reason": "residual_close"}
                    ),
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
        logger.info(
            "residual_closed symbol=%s qty=%d session=%s exit_id=%s",
            sym, qty, session_date, exit_id[:8],
        )
    except Exception as exc:
        logger.error("residual_close_failed symbol=%s err=%s", sym, exc, exc_info=True)


async def _close_one_residual_position(p: Any, executor: Executor) -> None:
    """Execute the 4-step residual-close for a single prior-session position.

    Steps: (1) find existing EXIT command to reuse for idempotency,
    (2) cancel open STOP/TARGET so the EXIT isn't rejected for over-selling,
    (3) verify broker holds the shares, (4) submit market EXIT.
    Returns immediately (no return value) — caller skips to next position.
    """
    sym = p["symbol"]
    position_id = p["id"]
    session_date = p["session"]
    qty = int(p["actual_quantity"] or p["planned_quantity"] or 0)

    # Step 1: find existing EXIT command and open STOP/TARGET commands
    async with _sessions() as db:
        existing_exit = await db.scalar(
            text("""SELECT id FROM orb_commands
                    WHERE position_id=:pid
                      AND command_type IN ('EXIT', 'EMERGENCY_EXIT')
                    ORDER BY submitted_at DESC LIMIT 1"""),
            {"pid": position_id},
        )
        sell_cmds = (
            (
                await db.execute(
                    text("""SELECT id, command_type, payload FROM orb_commands
                    WHERE position_id=:pid
                      AND command_type IN ('STOP', 'TARGET')"""),
                    {"pid": position_id},
                )
            )
            .mappings()
            .all()
        )

    # Step 2: cancel open STOP/TARGET before placing EXIT
    await _cancel_residual_stop_and_target(
        sym, list(sell_cmds), executor, stop_order_id=p.get("stop_order_id")
    )

    # Step 3: verify broker actually holds the shares
    try:
        held = await executor.get_symbol_holding(sym)
        if not held or held <= 0:
            logger.info(
                "residual_skip symbol=%s session=%s — no broker position", sym, session_date
            )
            async with _sessions.begin() as db:
                await db.execute(
                    text(
                        "UPDATE orb_positions"
                        " SET state='CLOSED', closed_at=coalesce(closed_at,now())"
                        " WHERE id=:pid"
                    ),
                    {"pid": position_id},
                )
                await db.execute(
                    text(
                        "UPDATE orb_reservations SET state='RELEASED', released_at=now()"
                        " WHERE position_id=:pid AND state!='RELEASED'"
                    ),
                    {"pid": position_id},
                )
            return
        qty = min(qty, held) if qty > 0 else held
    except Exception as exc:  # noqa: BLE001 — fail safe: no holding data → do not sell
        logger.warning("residual_holding_check_failed symbol=%s err=%s — skipping", sym, exc)
        return
    # Cap at what the position still owns per its own fills (bought - sold): the DB
    # actual_quantity is shares bought, and after a partial exit min(bought, held) would
    # sell unrelated shares of the same symbol.
    from app.orb_monitor import strategy_remaining_shares  # noqa: PLC0415

    remaining = await strategy_remaining_shares(position_id, executor)
    if remaining is not None:
        if remaining <= 0:
            # Flat by its own fills (e.g. a RESERVED/zero-fill row from a crashed session,
            # or an exit that filled unseen). Close the row and free its reservation, or it
            # stays open forever because shares of the symbol are held for another reason.
            logger.info("residual_close_flat symbol=%s session=%s — position flat by its "
                        "fills; closing row", sym, session_date)
            async with _sessions.begin() as db:
                await db.execute(
                    text("""UPDATE orb_positions
                            SET state = CASE WHEN coalesce(actual_quantity, 0) = 0
                                             THEN 'CANCELED' ELSE 'CLOSED' END,
                                closed_at = coalesce(closed_at, now())
                            WHERE id=:pid AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
                    {"pid": position_id},
                )
                await db.execute(
                    text("""UPDATE orb_reservations SET state='RELEASED', released_at=now()
                            WHERE position_id=:pid AND state!='RELEASED'"""),
                    {"pid": position_id},
                )
            return
        qty = min(qty, remaining)

    # Step 4: submit market EXIT
    await _submit_residual_exit(position_id, sym, qty, session_date, existing_exit, executor)


async def _close_prior_session_residuals(executor: Executor, today: date) -> None:
    """Market-sell any ORB positions from prior sessions that are still open.

    Called once per session startup, before OR collection begins. Handles the
    case where EOD liquidation failed (crash, restart, broker 403) and the
    position carried over. Without this, residuals accumulate forever and are
    never closed by the system.

    Safety:
    - Only touches positions from PRIOR sessions (session_date < today).
    - Checks for a pending EXIT command first — if one already exists (from a
      failed EOD attempt), reuses its client_order_id so Alpaca's idempotency
      layer deduplicates it. This prevents two simultaneous sell orders for the
      same shares (which would create a short position or 403).
    - Cancels any open STOP/TARGET orders before placing the EXIT so Alpaca
      does not reject the sell due to over-selling the position.
    - Verifies broker actually holds shares before submitting.
    - Non-blocking on fill: logs and continues; fill will reconcile normally.
    """
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""SELECT p.id, p.symbol, p.actual_quantity, p.planned_quantity,
                           p.stop_order_id, p.state, s.session
                    FROM   orb_positions p
                    JOIN   orb_sessions s ON s.id = p.session_id
                    WHERE  s.session < :today
                      AND  s.scope  = :scope
                      AND  p.state NOT IN ('CLOSED', 'CANCELED', 'REJECTED')"""),
                    {"today": today, "scope": settings.gate_scope},
                )
            )
            .mappings()
            .all()
        )

    if rows:
        logger.warning("prior_session_residuals found=%d — closing", len(rows))
        for p in rows:
            await _close_one_residual_position(p, executor)

    # Close broker positions in symbols ORB traded recently whose rows are all
    # terminal (e.g. a DB row marked CLOSED while shares remained, or a short left by
    # a double sell). Symbols ORB never traded are other holdings and are left alone.
    try:
        broker_positions = await executor.get_all_positions()
        if broker_positions:
            async with _sessions() as db:
                sym_rows = (
                    (
                        await db.execute(
                            text("""SELECT p.symbol, bool_or(
                                     p.state NOT IN ('CLOSED','CANCELED','REJECTED')) AS active
                            FROM orb_positions p
                            JOIN orb_sessions s ON s.id = p.session_id
                            WHERE s.scope = :scope
                              AND s.session >= :since
                            GROUP BY p.symbol"""),
                            {"scope": settings.gate_scope, "since": today - timedelta(days=10)},
                        )
                    )
                    .mappings()
                    .all()
                )
            orb_traded = {r["symbol"] for r in sym_rows}
            tracked = {r["symbol"] for r in sym_rows if r["active"]}
            for bp in broker_positions:
                sym = bp.get("symbol")
                if not sym or sym in tracked or sym not in orb_traded:
                    continue
                qty = int(float(bp.get("qty", 0) or 0))
                if qty == 0:
                    continue
                if qty > 0 and not settings.ALTOGUARDA_ORB_ACCOUNT_DEDICATED:
                    from app.alerting import fire  # noqa: PLC0415

                    logger.critical(
                        "orphan_long_not_sold symbol=%s qty=%d — shared account "
                        "(ALTOGUARDA_ORB_ACCOUNT_DEDICATED=false); review manually", sym, qty,
                    )
                    fire("orphan_long", f"{sym}: {qty} untracked shares in an ORB "
                                 "symbol (shared account — not sold)", symbol=sym, qty=qty)
                    continue
                try:
                    if qty > 0:
                        # Long orphan — market sell
                        orphan_id = hashlib.sha256(
                            f"orphan-close:{sym}:{today}".encode()
                        ).hexdigest()[:32]
                        await executor.submit_exit(
                            ExitIntent(symbol=sym, quantity=qty, client_order_id=orphan_id)
                        )
                    else:
                        # Short orphan (qty < 0) — buy-to-cover via position close API.
                        # Caused by double-sell race (emergency close + OCA stop both firing).
                        # submit_exit sends "side":"sell" which would over-sell; close_position
                        # lets Alpaca handle direction automatically.
                        await executor.close_position(sym)
                    logger.warning("orphan_position_closed symbol=%s qty=%d", sym, qty)
                    from app.alerting import fire  # noqa: PLC0415

                    fire("orphan_closed", f"{sym}: closed {qty} untracked shares left "
                                 "from a prior session", severity="warning", symbol=sym, qty=qty)
                except Exception as exc:
                    logger.error("orphan_position_close_failed symbol=%s err=%s", sym, exc,
                                 exc_info=True)
    except Exception as exc:
        logger.warning("orphan_position_check_failed err=%s", exc, exc_info=True)
