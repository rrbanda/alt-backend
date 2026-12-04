"""ORB EOD/session lifecycle phase functions."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import text

from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import ORBSessionState
from app.orb_or_collection import _fetch_intel_tiers_at_freeze
from app.orb_utilities import _et, _wait_until

logger = __import__("structlog").get_logger(__name__)


def _sess() -> ORBSessionState:
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


def _get_eod_liquidation() -> Any:
    from app.orb_worker import eod_liquidation

    return eod_liquidation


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
    entry_cutoff = session_close - timedelta(minutes=30)
    eod_liq_start = session_close - timedelta(minutes=15)

    # Intraday rescan at 10:30 AM ET — refresh intelligence tiers for late breakouts.
    # Zarattini (2024) finds ORB candidates emerge throughout the first 90 minutes.
    # Candidates with updated catalyst scores are re-ranked at 10:30 AM.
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
            except Exception as exc:
                logger.warning("intraday_rescan_failed err=%s — using prior tiers", exc)

    # Monitor until entry cutoff
    await _wait_until(entry_cutoff)
    sess.new_entries_open = False
    logger.info("entry_window_closed — no new entries")

    # EOD liquidation
    await _wait_until(eod_liq_start)
    await _get_eod_liquidation()(sess.session_id, executor, session=sess)

    # Wait for session close + 5 min reconciliation
    await _wait_until(session_close + timedelta(minutes=5))

    # Final reconcile
    try:
        strategy_syms = {
            pos.symbol for pos in sess.active_positions.values() if not pos.is_terminal()
        }
        if strategy_syms:
            all_positions = await executor.get_all_positions()
            for p in all_positions:
                if p.get("symbol") in strategy_syms:
                    logger.error(
                        "RESIDUAL_POSITION_AFTER_CLOSE symbol=%s qty=%s",
                        p["symbol"],
                        p.get("qty"),
                    )
    except Exception as exc:
        logger.warning("post_session_reconcile_error err=%s", exc)

    # Cancel background tasks
    for t in (trade_task, recon_task, poll_task):
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    if stream_task is not None and not stream_task.done():
        stream_task.cancel()
        try:
            await stream_task
        except asyncio.CancelledError:
            pass
    # Cancel intelligence refresh
    _refresh = sess.intel_refresh_task
    if _refresh is not None and not _refresh.done():
        _refresh.cancel()
        try:
            await _refresh
        except asyncio.CancelledError:
            pass


async def _session_post_cleanup(session_date: date, session: ORBSessionState | None = None) -> None:
    """Cancel pending confirmation tasks and persist session stats to DB."""
    sess = session if session is not None else _sess()
    # Cancel any dangling candle-close confirmation tasks
    for _sym, _task in list(sess.pending_confirmations.items()):
        _task.cancel()
    sess.pending_confirmations.clear()
    # Cancel any in-flight attribution write tasks (prevent cross-session DB writes)
    for _attr_task in list(sess.attribution_tasks):
        _attr_task.cancel()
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
        except Exception as exc:
            logger.warning("session_stats_persist_failed err=%s", exc)

    logger.info("orb_session_complete date=%s", session_date)

    # Clear module-level session state so stale state is never accessible
    # between sessions. The assert in _sess() catches any post-session access.
    import app.orb_worker as _ow

    _ow._session = None
