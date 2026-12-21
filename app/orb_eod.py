"""ORB EOD/session lifecycle phase functions — EOD liquidation, session teardown."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import ORBSessionState
from app.orb_monitor import _eod_exit_one_position
from app.orb_or_collection import _fetch_intel_tiers_at_freeze
from app.orb_utilities import (
    ORDER_TERMINAL_STATUSES,
    _et,
    _wait_until,
    classify_exit,
    record_order_failure,
    release_reservation,
)
from app.research import alt_orb

logger = __import__("structlog").get_logger(__name__)


def _sess() -> ORBSessionState:
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


async def _eod_cancel_entry_order(sym: str, broker_id: str, executor: Executor) -> None:
    """Cancel an open SUBMITTED entry order at EOD."""
    try:
        cancelled = await executor.cancel_order(broker_id)
        if cancelled:
            logger.info("eod_cancel_entry symbol=%s", sym)
        else:
            logger.debug("eod_cancel_entry_already_terminal symbol=%s", sym)
    except Exception as exc:
        logger.warning("eod_cancel_failed symbol=%s err=%s", sym, exc, exc_info=True)


async def _eod_reserved_position(p: Any, executor: Executor, sess: ORBSessionState) -> None:
    """RESERVED row: adopt a live order left by a crash mid-POST, else release the slot."""
    sym = p["symbol"]
    position_id = p["id"]
    # Usually the entry never reached the broker — but a crash mid-POST can
    # leave a live order behind a RESERVED row. Ask the broker (the
    # client_order_id is the position id) before releasing anything.
    try:
        _os = await executor.get_order_state(position_id)
    except Exception as _exc:
        logger.error("eod_reserved_lookup_failed symbol=%s err=%s — left for the "
                     "next liquidation pass", sym, _exc, exc_info=True)
        return
    if _os is not None:
        logger.error("eod_reserved_live_at_broker symbol=%s status=%s filled=%d — "
                     "adopting", sym, _os.status, _os.filled_qty)
        if _os.status not in ORDER_TERMINAL_STATUSES:
            await _eod_cancel_entry_order(sym, _os.broker_order_id, executor)
        async with _sessions.begin() as db:
            await db.execute(
                text("""UPDATE orb_positions SET state='RECOVERING',
                               broker_order_id=:bid
                        WHERE id=:pid AND state='RESERVED'"""),
                {"pid": position_id, "bid": _os.broker_order_id},
            )
        from app.orb_monitor import reconcile_position  # noqa: PLC0415

        await reconcile_position(position_id, executor, session=sess)
        return
    async with _sessions.begin() as db:
        await db.execute(
            text("UPDATE orb_positions SET state='CANCELED' WHERE id=:pid AND state='RESERVED'"),
            {"pid": position_id},
        )
        await release_reservation(db, position_id)
    logger.info("eod_cancel_reserved symbol=%s position_id=%s", sym, position_id[:8])


async def _eod_submitted_position(p: Any, executor: Executor, sess: ORBSessionState) -> None:
    """SUBMITTED row: cancel the entry; exit any shares a partial fill already bought."""
    sym = p["symbol"]
    bid = p.get("broker_order_id")
    if bid:
        await _eod_cancel_entry_order(sym, bid, executor)
    # Partial fills: cancel only stops new shares; already-filled shares must be exited.
    actual_qty = int(p.get("actual_quantity") or 0)
    if actual_qty > 0:
        logger.warning(
            "eod_submitted_partial_fill sym=%s qty=%d — submitting emergency exit",
            sym,
            actual_qty,
        )
        await _eod_exit_one_position(
            position_id=p["id"],
            sym=sym,
            state=p["state"],
            broker_order_id=p.get("broker_order_id"),
            stop_order_id=p.get("stop_order_id"),
            db_actual_qty=actual_qty,
            executor=executor,
            session=sess,
        )


async def _eod_held_position(p: Any, executor: Executor, sess: ORBSessionState) -> None:
    """Filled / protected / recovering / exiting row: cancel a working parent, then exit."""
    sym = p["symbol"]
    state = p["state"]
    # Bracket rows are PROTECTED from submission, before any fill — a still-working
    # parent could fill after liquidation and leave an overnight position.
    bid = p.get("broker_order_id")
    if bid and state in ("PROTECTED", "RECOVERING"):
        try:
            entry_os = await executor.get_order_state_by_broker_id(bid)
            if entry_os and entry_os.status in (
                "new", "accepted", "pending_new", "partially_filled", "held",
            ):
                await _eod_cancel_entry_order(sym, bid, executor)
        except Exception as exc:
            logger.warning("eod_entry_state_check_failed sym=%s err=%s", sym, exc, exc_info=True)
    await _eod_exit_one_position(
        position_id=p["id"],
        sym=sym,
        state=state,
        broker_order_id=p.get("broker_order_id"),
        stop_order_id=p.get("stop_order_id"),
        db_actual_qty=int(p.get("actual_quantity") or 0),
        executor=executor,
        session=sess,
    )


async def eod_liquidation(
    session_id: str, executor: Executor, session: ORBSessionState | None = None
) -> None:
    """Cancel outstanding entries; market-close all strategy-owned positions.

    Always queries the DB for position state — never relies on process-local
    active_positions which may be stale or incomplete after restart.
    Uses actual_quantity from DB for sell orders; never uses planned_quantity
    as a substitute for unknown actual ownership.
    Does not sell unrelated account holdings.
    """
    sess = session if session is not None else _sess()
    logger.info("eod_liquidation_start session_id=%s", session_id[:16])

    # Authoritative position list from DB (not process-local dict)
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""SELECT id, symbol, state, actual_quantity, planned_quantity,
                           broker_order_id, stop_order_id
                    FROM orb_positions
                    WHERE session_id=:sid
                      AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
                    {"sid": session_id},
                )
            )
            .mappings()
            .all()
        )

    for p in rows:
        sym = p["symbol"]
        state = p["state"]
        try:
            if state == "RESERVED":
                await _eod_reserved_position(p, executor, sess)
            elif state == "SUBMITTED":
                await _eod_submitted_position(p, executor, sess)
            elif state in ("FILLED", "PARTIAL_FILLED", "PROTECTED", "RECOVERING", "EXITING"):
                await _eod_held_position(p, executor, sess)
        except Exception as exc:
            logger.error(
                "eod_liquidation_position_error sym=%s state=%s err=%s — continuing with remaining positions",
                sym, state, exc, exc_info=True,
            )

    logger.info("eod_liquidation_complete session_id=%s", session_id[:16])


EOD_VERIFY_INTERVAL_SECONDS = 45
EOD_FINAL_MARGIN = timedelta(minutes=2)


async def _still_held_positions(
    session_id: str, executor: Executor, session: ORBSessionState | None = None
) -> list[tuple[str, str, int]]:
    """[(position_id, symbol, strategy_remaining)] for open positions the broker still holds."""
    from app.orb_monitor import reconcile_position, strategy_remaining_shares  # noqa: PLC0415

    async with _sessions() as db:
        rows = (await db.execute(
            text("""SELECT id, symbol FROM orb_positions WHERE session_id=:sid
                    AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
            {"sid": session_id},
        )).mappings().all()
    if not rows:
        return []
    held = {str(p.get("symbol")): int(float(p.get("qty") or 0))
            for p in await executor.get_all_positions()}
    out = []
    for r in rows:
        if held.get(r["symbol"], 0) <= 0:
            continue
        remaining = await strategy_remaining_shares(r["id"], executor)
        if remaining == 0:
            # Exit filled; let reconcile record the close.
            try:
                await reconcile_position(r["id"], executor, session=session)
            except Exception as exc:
                logger.debug(
                    "eod_verify_reconcile_failed pid=%s err=%s", r["id"][:8], exc, exc_info=True
                )
            continue
        out.append((r["id"], r["symbol"], remaining if remaining is not None else -1))
    return out


async def ensure_flat_before_close(
    session_close: datetime, executor: Executor, session: ORBSessionState | None = None
) -> None:
    """Re-check after EOD liquidation and retry until every strategy position is flat.

    eod_liquidation is idempotent (per-attempt exit ids: a live exit is deduplicated, a
    dead one replaced; sells capped at the position's own remaining shares), so it is
    simply re-run every 45 s until close - 2 min. Anything still held then is a CRITICAL
    alert: after the close a market order only queues for the next open, and the day
    stop has already been cancelled, so the position would sit overnight unprotected.
    """
    from app.alerting import fire  # noqa: PLC0415

    sess = session if session is not None else _sess()
    deadline = session_close - EOD_FINAL_MARGIN
    still: list[tuple[str, str, int]] = []
    while True:
        await asyncio.sleep(EOD_VERIFY_INTERVAL_SECONDS)
        try:
            still = await _still_held_positions(sess.session_id, executor, session=sess)
        except Exception as exc:
            logger.warning("eod_verify_failed err=%r — retrying", exc, exc_info=True)
            still = still or [("?", "?", -1)]
        if not still:
            logger.info("eod_verified_flat — no strategy position held")
            return
        if datetime.now(UTC) >= deadline:
            break
        logger.warning("eod_not_flat_retrying positions=%s", [(s, q) for _, s, q in still])
        try:
            await eod_liquidation(sess.session_id, executor, session=sess)
        except Exception as exc:  # keep verifying; never abort the EOD phase
            logger.error("eod_liquidation_retry_failed err=%r", exc, exc_info=True)
    for pid, sym, qty in still:
        logger.critical(
            "EOD_NOT_FLAT symbol=%s pid=%s strategy_qty=%s — position will be held overnight "
            "without a stop unless closed manually", sym, pid[:8], qty,
        )
    fire("eod_not_flat", "strategy positions still held at the close: "
                 + ", ".join(f"{s}({q})" for _, s, q in still))


async def _intraday_rescan(session_date: date, sess: ORBSessionState) -> None:
    """Intraday rescan at 10:30 AM ET — refresh intelligence tiers for late breakouts.

    Zarattini (2024) finds ORB candidates emerge throughout the first 90 minutes.
    Candidates with updated catalyst scores are re-ranked at 10:30 AM.
    """
    intraday_rescan_time = _et(session_date, time(10, 30))
    if datetime.now(UTC) < intraday_rescan_time:
        await _wait_until(intraday_rescan_time)
        if sess.new_entries_open and sess.intel_consumer:
            try:
                # _fetch_intel_tiers_at_freeze mutates sess.intel_tier directly;
                # the local `tiers` return value is redundant — read sess.intel_tier after.
                await _fetch_intel_tiers_at_freeze(
                    sess.candidates, sess.cand_snap_id or "", session=sess
                )
                _approved = sum(1 for t in sess.intel_tier.values() if t == "approved")
                logger.info(
                    "intraday_rescan_complete approved=%d doubtful=%d",
                    _approved,
                    sum(1 for t in sess.intel_tier.values() if t == "doubtful"),
                )
            except Exception as exc:  # noqa: BLE001 — alt-agi input fails open (prior tiers)
                logger.warning("intraday_rescan_failed err=%s — using prior tiers", exc)


async def _exit_residuals_after_close(executor: Executor, sess: ORBSessionState) -> None:
    """Final reconcile: detect AND close any residual strategy shares.

    Sells only what each position still owns per its own fills (never other shares of
    the same symbol), with the exit id chain (a dead earlier exit gets a fresh id). After
    the close the order queues for the next open — the alert matters more than the order.
    """
    try:
        from app.alerting import fire  # noqa: PLC0415
        from app.execution.intents import ExitIntent  # noqa: PLC0415
        from app.orb_stops import usable_client_id  # noqa: PLC0415

        for pid, sym, remaining in await _still_held_positions(sess.session_id, executor,
                                                               session=sess):
            held = await executor.get_symbol_holding(sym) or 0
            qty = min(held, remaining) if remaining > 0 else 0
            logger.error(
                "RESIDUAL_POSITION_AFTER_CLOSE symbol=%s strategy_qty=%s held=%s — exiting",
                sym, remaining, held,
            )
            if qty <= 0:
                fire("residual_after_close", f"{sym}: strategy quantity unknown; "
                             "close manually", symbol=sym)
                continue
            try:
                cid = await usable_client_id(f"exit:{pid}", executor)
                await executor.submit_exit(ExitIntent(symbol=sym, quantity=qty, client_order_id=cid))
                logger.error("residual_exit_queued symbol=%s qty=%d (fills at next open)", sym, qty)
                fire("residual_after_close", f"{sym}: {qty} shares held after the close; "
                             "exit queued for the next open", symbol=sym, qty=qty)
            except Exception as close_exc:
                logger.critical(
                    "residual_exit_failed symbol=%s err=%s", sym, close_exc, exc_info=True
                )
                record_order_failure(sym, "residual_exit", close_exc)
                fire("residual_exit_failed", f"{sym}: could not queue exit: {close_exc!r}",
                             symbol=sym)
    except Exception as exc:
        logger.warning("post_session_reconcile_error err=%s", exc, exc_info=True)


def _reraise_if_cancelling() -> None:
    """After awaiting a task we cancelled, its CancelledError is expected; but if the
    current (EOD) task is itself being cancelled, propagate instead of swallowing it."""
    cur = asyncio.current_task()
    if cur is not None and cur.cancelling():
        raise asyncio.CancelledError


async def _cancel_session_tasks(
    trade_task: asyncio.Task[None],
    recon_task: asyncio.Task[None],
    poll_task: asyncio.Task[None],
    stream_task: asyncio.Task[None] | None,
    sess: ORBSessionState,
) -> None:
    """Cancel the session's background tasks and wait for each to finish."""
    tasks = (trade_task, recon_task, poll_task, *sess.background_tasks)
    # Request every cancel up front: if this teardown is itself cancelled mid-way (and
    # re-raises), no task is left running un-cancelled.
    extra = [x for x in (stream_task, sess.intel_refresh_task) if x is not None and not x.done()]
    for t in (*tasks, *extra):
        t.cancel()
    for t in tasks:
        try:
            await t
        except asyncio.CancelledError:
            _reraise_if_cancelling()
        except Exception as exc:
            logger.debug("session_task_teardown_error task=%s err=%s", t.get_name(), exc,
                         exc_info=True)
    if stream_task is not None and not stream_task.done():
        stream_task.cancel()
        try:
            await stream_task
        except asyncio.CancelledError:
            _reraise_if_cancelling()
    # Cancel intelligence refresh
    _refresh = sess.intel_refresh_task
    if _refresh is not None and not _refresh.done():
        _refresh.cancel()
        try:
            await _refresh
        except asyncio.CancelledError:
            _reraise_if_cancelling()


async def _session_eod_phase(
    executor: Executor,
    session_date: date,
    session_close: datetime,
    trade_task: asyncio.Task[None],
    recon_task: asyncio.Task[None],
    poll_task: asyncio.Task[None],
    stream_task: asyncio.Task[None] | None,
    session: ORBSessionState | None = None,
) -> None:
    """Intraday rescan, entry window, EOD liquidation, task teardown."""
    sess = session if session is not None else _sess()
    # RULE_MANIFEST (also read by the backtest preset), or this session's regime playbook.
    entry_cutoff = alt_orb.entry_cutoff_time(session_close, sess.rules)
    eod_liq_start = alt_orb.eod_liquidation_time(session_close, sess.rules)

    await _intraday_rescan(session_date, sess)

    # Monitor until entry cutoff
    await _wait_until(entry_cutoff)
    sess.new_entries_open = False
    logger.info("entry_window_closed — no new entries")

    # EOD liquidation, then verify flat before the close (retrying while orders still
    # execute today — after the close a market order only queues for the next open).
    await _wait_until(eod_liq_start)
    await eod_liquidation(sess.session_id, executor, session=sess)
    try:
        await ensure_flat_before_close(session_close, executor, session=sess)
    except Exception as exc:  # teardown below must still run
        logger.error("eod_verify_flat_error err=%r", exc, exc_info=True)

    # Wait for session close + 5 min reconciliation
    await _wait_until(session_close + timedelta(minutes=5))

    await _exit_residuals_after_close(executor, sess)
    await _cancel_session_tasks(trade_task, recon_task, poll_task, stream_task, sess)


def _closed_trades_from_rows(rows: Any) -> list[dict[str, Any]]:
    """TRADE_OUTCOME trade dicts from the publish query's rows."""
    closed_trades = []
    for r in rows:
        closed_trades.append({
            "symbol": r["symbol"],
            "gross_pnl": float(r["realized_pnl_usd"] or 0),
            "quantity": int(r["actual_quantity"] or 0),
            "avg_entry": float(r["actual_avg_entry"] or 0),
            "stop_price": float(r["actual_stop_price"] or 0),
            "close_reason": classify_exit({t: 1 for t in (r.get("sell_types") or [])}),
            "costs_known": True,
        })
    return closed_trades


def _trade_outcome_payload(
    session_date: date, sess: ORBSessionState, closed_trades: list[dict[str, Any]]
) -> dict[str, Any]:
    """TRADE_OUTCOME snapshot body with a deterministic snapshot id."""
    import hashlib

    from app.research import alt_orb

    # Deterministic per (session, closed-trade set): a re-run of EOD for the
    # same session (worker restart, retry) re-sends the same id and gets 409
    # from alt-agi (observed_at differs, so the canonical digest differs) —
    # treated as "already published" below, so the debrief never sees the
    # same trades twice. A changed trade set gets a new id. Earlier
    # snapshots used a random uuid suffix, so no published id can collide.
    trades_digest = hashlib.sha256(
        json.dumps(closed_trades, sort_keys=True).encode()
    ).hexdigest()
    snap_id = f"trade-outcome-{session_date}-{trades_digest[:12]}"
    now = datetime.now(UTC)
    return {
        "snapshot_id": snap_id,
        "snapshot_type": "TRADE_OUTCOME",
        "context": {
            "installation_id": "alt-backend-orb-worker",
            "environment": str(getattr(settings, "ENVIRONMENT", "paper")),
            "account_ref": str(
                getattr(settings, "ALTOGUARDA_PAPER_ACCOUNT_ID", "")
            ),
            "strategy_id": alt_orb.ID,
            "strategy_version": alt_orb.VERSION,
            "config_digest": alt_orb.config()["digest"],
            "data_feed": sess.resolved_feed,
            "source_type": "PAPER_ACTUAL",
            # alt-agi stores the snapshot's session_id/session_date columns
            # from context (not payload); session-scoped reads such as
            # list_snapshots(snapshot_type=TRADE_OUTCOME, session_date=...)
            # used by the post-close debrief filter on them.
            "session_id": str(sess.session_id) if sess.session_id else None,
            "session_date": str(session_date),
        },
        "source_ref": f"orb-session-{session_date}",
        "content_digest": trades_digest[:16],
        "observed_at": now.isoformat(),
        "available_at": now.isoformat(),
        "quality": "COMPLETE",
        "payload": {
            "session_date": str(session_date),
            "session_id": sess.session_id,
            "closed_trades": closed_trades,
            "session_stats": dict(sess.session_stats),
        },
    }


async def _post_trade_outcome(
    agi_url: str, agi_token: str, session_date: date, payload: dict[str, Any], n_trades: int
) -> None:
    import httpx

    snap_id = payload["snapshot_id"]
    async with httpx.AsyncClient(timeout=15.0) as client:
        headers = {"Authorization": f"Bearer {agi_token}"} if agi_token else {}
        headers["Content-Type"] = "application/json"
        resp = await client.post(
            f"{agi_url.rstrip('/')}/v1/snapshots",
            headers=headers,
            json=payload,
        )
    if resp.status_code in (200, 201):
        logger.info(
            "trade_outcome_published session=%s trades=%d snap=%s",
            session_date, n_trades, snap_id[:16],
        )
    elif resp.status_code == 409:
        # Same deterministic id already published for this session's trade set.
        logger.info("trade_outcome_already_published session=%s snap=%s",
                    session_date, snap_id)
    else:
        # alt-agi refused the snapshot (e.g. 422): the debrief will have no trade
        # results for this session — loud, but never fatal for the worker.
        logger.error(
            "trade_outcome_publish_failed status=%d body=%s",
            resp.status_code, resp.text[:200],
        )


async def _emit_eod(session_date: date, sess: ORBSessionState) -> None:
    """session.eod desk event: the day's result and refusals by reason. Never raises."""
    from app.desk_events import emit as desk_emit  # noqa: PLC0415

    refusals: dict[str, int] = {}
    if sess.session_id:
        try:
            async with _sessions() as db:
                rows = (await db.execute(text(
                    "SELECT split_part(decision, ':', 1) AS reason, count(*) AS n "
                    "FROM orb_signals WHERE session_id=:sid AND decision <> 'ELIGIBLE' "
                    "GROUP BY 1 ORDER BY 2 DESC"), {"sid": sess.session_id})).mappings().all()
            refusals = {str(r["reason"]): int(r["n"]) for r in rows}
        except Exception as exc:  # noqa: BLE001 — narration only; the event goes out without it
            logger.warning("desk_eod_refusals_failed err=%s", exc)
    stats = sess.session_stats
    desk_emit("session.eod", session_date, realized_pnl=sess.realized_pnl,
              attempted=int(stats.get("attempted", 0)), rejected=int(stats.get("rejected", 0)),
              halt_reason=sess.entries_halt_reason or None, refusals=refusals)


async def _publish_trade_outcome(
    session_date: date, session: ORBSessionState | None = None
) -> None:
    """Publish TRADE_OUTCOME snapshot to alt-agi after session close.

    Sends closed trade results so the session-debrief skill can evaluate
    performance and refine the ranking model. Fail-open — a publish failure
    does not affect the trading session or DB state.
    """
    sess = session if session is not None else _sess()
    agi_url = getattr(settings, "ALT_AGI_API_URL", "")
    agi_token = getattr(settings, "ALT_AGI_API_TOKEN", "")
    if not agi_url:
        return

    try:
        async with _sessions() as db:
            rows = (
                (
                    await db.execute(
                        # orb_positions has no close_reason column: the exit reason comes
                        # from the sell commands the position has (same rule as the
                        # session counters). 0-share closes (unfilled entries) are no trade.
                        text("""SELECT p.symbol, p.realized_pnl_usd, p.actual_quantity,
                               p.actual_avg_entry, p.actual_stop_price,
                               (SELECT array_agg(DISTINCT c.command_type)
                                  FROM orb_commands c
                                 WHERE c.position_id = p.id
                                   AND c.command_type IN
                                       ('STOP', 'EXIT', 'EMERGENCY_EXIT', 'TARGET')
                               ) AS sell_types
                        FROM orb_positions p
                        WHERE p.session_id=:sid AND p.state='CLOSED'
                          AND p.actual_quantity > 0"""),
                        {"sid": sess.session_id},
                    )
                )
                .mappings()
                .all()
            )

        if not rows:
            logger.info("trade_outcome_nothing_to_publish session=%s (no filled, closed positions)",
                        session_date)
            return
        closed_trades = _closed_trades_from_rows(rows)
        payload = _trade_outcome_payload(session_date, sess, closed_trades)
        await _post_trade_outcome(agi_url, agi_token, session_date, payload, len(closed_trades))
    except Exception as exc:
        # Was DEBUG: a broken query (selecting a non-existent column) failed silently on
        # every session and no TRADE_OUTCOME ever reached alt-agi.
        logger.error("trade_outcome_publish_error err=%s — non-fatal", exc, exc_info=True)


async def _session_post_cleanup(session_date: date, session: ORBSessionState | None = None) -> None:
    """Cancel pending confirmation tasks and persist session stats to DB."""
    sess = session if session is not None else _sess()
    # Cancel any dangling candle-close confirmation tasks
    for _sym, _task in list(sess.pending_confirmations.items()):
        _task.cancel()
    sess.pending_confirmations.clear()
    for _bg in sess.background_tasks:
        _bg.cancel()
    sess.background_tasks.clear()
    # Flush in-flight attribution writes — wait up to 5s, then cancel stragglers.
    # Cancelling immediately (previous behaviour) dropped attribution rows that were
    # mid-commit, causing the Record page to show all trades as "Unranked".
    _pending_attr = [t for t in sess.attribution_tasks if not t.done()]
    if _pending_attr:
        _done, _still_pending = await asyncio.wait(_pending_attr, timeout=5.0)
        for _t in _still_pending:
            _t.cancel()
    sess.attribution_tasks.clear()

    logger.info(
        "orb_session_summary date=%s entries_attempted=%d",
        session_date,
        sess.session_stats.get("attempted", 0),
    )

    # Persist session stats to DB (Gap 3 — dashboard data).
    # Writes the in-memory sess.session_stats dict to orb_sessions.session_stats
    # so the UI can query session-level performance without parsing logs.
    if sess.session_id and sess.session_stats:
        try:
            async with _sessions.begin() as db:
                await db.execute(
                    text("""
                        UPDATE orb_sessions
                        SET session_stats = :stats
                        WHERE id = :sid
                    """),
                    {
                        "sid": sess.session_id,
                        "stats": json.dumps(
                            {
                                # gross_pnl is stored as int(cents), convert to float USD for display  # noqa: E501
                                k: round(v / 100, 2) if k == "gross_pnl" else v
                                for k, v in sess.session_stats.items()
                            }
                        ),
                    },
                )
            logger.info(
                "session_stats_persisted session_id=%s stats=%s",
                sess.session_id[:16],
                sess.session_stats,
            )
        except Exception as exc:  # noqa: BLE001 — dashboard stats only; trading state is in the DB
            logger.warning("session_stats_persist_failed err=%s", exc)

    logger.info("orb_session_complete date=%s", session_date)
    await _emit_eod(session_date, sess)

    # Publish TRADE_OUTCOME to alt-agi so the session-debrief skill has data.
    # Without this, the entire learning loop (debrief → ExperimentResult → patches) is dead.
    await _publish_trade_outcome(session_date, sess)

    # Clear module-level session state so stale state is never accessible
    # between sessions. The assert in _sess() catches any post-session access.
    import app.orb_worker as _ow

    _ow._session = None
