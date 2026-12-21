"""ALT-ORB-01 autonomous intraday opening range breakout executor.

Authorization: ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true in environment.
No standing grant, no AAPL proof, no pilot consent required.
Manages its own orb_positions / orb_commands tables.

Lifecycle per session:
  PRE-MARKET → OR COLLECTION (09:30–09:35) → FINALIZE+FREEZE
  → ENTRY WINDOW (continuous) → ENTRY CUTOFF (close-30m)
  → EOD LIQUIDATION (close-15m) → POST-CLOSE RECONCILE

Fixes applied vs v1:
  F1  OR finalization called BEFORE get_opening_range (not after)
  F2  db.commit() removed from persist_session/finalize_candidates
  F3  FK insert order: signal → position → reservation → command
  F4  Trade-update stream connected to handle_fill()
  F5  Alpaca exchange calendar used (holiday/early-close support)
  F6  Feed resolved to iex/sip at session start (not stored as "auto")
  F7  500-asset cap removed; full universe processed in batches
  F8  Allocation reads live DB exposure, not process-local dict
  F9  Restart recovery: existing frozen session restored from DB
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import ORBSessionState
from app.orb_cleanup import _close_prior_session_residuals
from app.orb_eod import _session_eod_phase, _session_post_cleanup
from app.orb_monitor import (
    _handle_order_terminal,
    _periodic_reconciliation,
    _poll_orders_fallback,
    handle_fill,
)
from app.orb_or_collection import _refresh_market_regime
from app.orb_restore import _session_restore_branch
from app.orb_risk import risk_monitor_loop
from app.orb_session import (
    _build_fresh_universe,
    _check_spy_regime,
    _session_or_collection_branch,
)
from app.orb_utilities import (
    ET,
    _authorized,
    _et,
    _nullctx,
    _resolve_feed,
    _sleep_until,
    disabled_agi_levers,
)
from app.research import alt_orb
from app.services.intelligence_consumer import build_consumer_from_settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Single session state container — replaces 18 separate module-level globals.
# Set to a fresh ORBSessionState at run_session() start; None between sessions.
# ---------------------------------------------------------------------------
_session: ORBSessionState | None = None


def _sess() -> ORBSessionState:
    """Return the current session state, asserting it is not None.

    All functions that call _sess() run only inside run_session() where _session
    is guaranteed to be a live ORBSessionState instance. The assertion is a
    correctness guard — it converts the mypy union-attr errors into a runtime
    check that is always satisfied in production.
    """
    assert _session is not None, "_sess() called outside of an active run_session()"
    return _session


# ---------------------------------------------------------------------------
# F4: Trade-update stream listener
# ---------------------------------------------------------------------------


async def _listen_trade_updates(
    executor: Executor, session: ORBSessionState | None = None
) -> None:
    """Subscribe to broker trade_updates and dispatch fills to handle_fill().
    F4: connects the existing handle_fill() to the running session.
    Wraps executor.subscribe_trade_updates as a create_task-compatible coroutine.
    """
    sess = session if session is not None else _sess()

    async def on_fill(fill_event: dict[str, Any]) -> None:
        await handle_fill(fill_event, executor, session=sess)

    async def on_terminal(broker_order_id: str, event: str, _exec: Executor) -> None:
        await _handle_order_terminal(broker_order_id, event, executor, session=sess)

    try:
        await executor.subscribe_trade_updates(on_fill, on_terminal)
    except asyncio.CancelledError:
        logger.info("trade_updates_stream_stopped")


async def run_session(
    session_date: date,
    executor: Executor | None = None,
) -> None:
    """Run one full trading session for ALT-ORB-01.

    executor: inject an Executor for testing (SimulatedExecutor).
              Defaults to AlpacaExecutor() when None.
    """
    from app.execution.alpaca import AlpacaExecutor

    if not _authorized():
        logger.error("ORB_SESSION_NOT_AUTHORIZED")
        return

    # Create a fresh ORBSessionState for this session — replaces all 18 prior globals.
    # Each session gets its own instance; no state leaks between sessions.
    global _session
    _session = ORBSessionState(
        session_id="",  # populated after persist_session below
        session_date=session_date,
        resolved_feed=_resolve_feed(),
        intel_consumer=build_consumer_from_settings(),
        agi_levers_disabled=disabled_agi_levers(),
    )
    sess = _session  # explicit local reference — thread through all sub-calls
    logger.info(
        "alt_agi_levers enabled=%s disabled=%s",
        bool(getattr(settings, "ALT_AGI_LEVERS_ENABLED", True)),
        ",".join(sorted(sess.agi_levers_disabled)) or "-",
    )

    _created_executor = executor is None
    if _created_executor:
        executor = AlpacaExecutor(base_url=settings.ALPACA_BASE_URL)
    assert executor is not None  # always set above when _created_executor

    _bind_session_log_context(session_date, sess)

    logger.info(
        "orb_session_start date=%s feed=%s intel_mode=%s executor=%s",
        session_date,
        sess.resolved_feed,
        getattr(sess.intel_consumer, "_mode", None) if sess.intel_consumer else "disabled",
        type(executor).__name__,
    )

    from app.desk_events import emit as desk_emit  # noqa: PLC0415

    desk_emit("session.start", session_date, feed=sess.resolved_feed,
              agi_levers_disabled=sorted(sess.agi_levers_disabled))
    try:
        async with executor if _created_executor else _nullctx(executor):
            await _run_session_phases(session_date, executor, sess)
    finally:
        await _session_post_cleanup(session_date, session=sess)
        _session = None  # let heartbeat revert to "idle" so probe passes during overnight sleep


def _bind_session_log_context(session_date: date, sess: ORBSessionState) -> None:
    """Bind session context so every log line in this session carries it.

    Uses structlog's contextvars — async-safe, propagates automatically.
    """
    try:
        import structlog as _sl

        _sl.contextvars.clear_contextvars()
        _sl.contextvars.bind_contextvars(
            session_date=str(session_date),
            feed=sess.resolved_feed,
            environment=settings.ENVIRONMENT,
        )
    except Exception as exc:  # noqa: BLE001 — log context is cosmetic; never block the session
        # structlog not configured yet — logging still works via stdlib
        logger.debug("log_context_bind_failed err=%s", exc)


async def _run_session_phases(
    session_date: date, executor: Executor, sess: ORBSessionState
) -> None:
    """Pre-market checks → restore or OR collection → monitors → EOD (inside the executor)."""
    # F5: use exchange calendar — skip if market closed (holiday/weekend)
    schedule = await executor.get_session_schedule(session_date)
    if schedule is None:
        logger.info("market_closed date=%s — skipping session", session_date)
        return
    session_close = schedule.close_utc
    sess.session_close = session_close

    if not await _account_identity_ok(executor):
        return

    # Close any positions from prior sessions that failed to exit (crash, EOD 403, etc.).
    # Runs before OR collection so the account is clean before today's session begins.
    await _close_prior_session_residuals(executor, session_date)

    # Fetch SPY prior close for relative-strength check + log SMA200 context.
    # Does NOT block entries — RVOL and catalyst filters handle directionless days.
    await _check_spy_regime(executor, session_date, session=sess)
    # Fetch MarketRegimeAssessment from alt-agi (pre-market). alt-agi publishes a
    # premarket regime between 08:00 and 09:28 ET and supersedes it at the open
    # with the opening gap; _fetch_intel_tiers_at_freeze refreshes it at 09:35:30,
    # 09:39:30 and 10:30 before/while entries are sized. Applied only in
    # active_paper (see orb_entry.compute_entry_size).
    await _refresh_market_regime(session=sess)

    _check_macro_calendar_coverage(session_date)
    _init_session_stats(session_date, sess)
    _apply_regime_playbook(sess)

    started = await _start_or_restore_session(session_date, executor, session_close, sess)
    if started is None:
        return
    _finalized_at, stream_task = started

    trade_task = asyncio.create_task(
        _listen_trade_updates(executor, session=sess), name="orb-trade-updates"
    )
    recon_task = asyncio.create_task(
        _periodic_reconciliation(executor, session=sess), name="orb-periodic-recon"
    )
    poll_task = asyncio.create_task(
        _poll_orders_fallback(executor, session=sess), name="orb-poll-fallback"
    )
    sess.background_tasks.add(
        asyncio.create_task(risk_monitor_loop(executor, sess), name="orb-risk-monitor")
    )

    await _session_eod_phase(
        executor,
        session_date,
        session_close,
        trade_task,
        recon_task,
        poll_task,
        stream_task,
        session=sess,
    )


async def _account_identity_ok(executor: Executor) -> bool:
    """Verify account identity (paper uses PAPER_ACCOUNT_ID; live uses LIVE_ACCOUNT_ID)."""
    account = await executor.get_account()
    from app.config import TradingMode  # noqa: PLC0415
    expected = (
        settings.ALTOGUARDA_LIVE_ACCOUNT_ID
        if settings.TRADING_MODE == TradingMode.LIVE
        else settings.ALTOGUARDA_PAPER_ACCOUNT_ID
    )
    if account.id != expected and account.account_number != expected:
        logger.error(
            "ACCOUNT_IDENTITY_MISMATCH expected=%s got=%s", expected[:8], str(account.id)[:8]
        )
        return False
    return True


def _init_session_stats(session_date: date, sess: ORBSessionState) -> None:
    """Reset the dashboard counters for a new session (a restore adds to them)."""
    from app.orb_utilities import is_macro_blackout_day
    sess.session_stats = {
        "attempted": 0,
        "filled": 0,
        # exit counters by the sell that closed the position (classify_exit)
        "stopped": 0,
        "target_hit": 0,  # legacy TARGET legs only — no profit target (ADR-008)
        "eod": 0,
        "emergency": 0,
        "losses": 0,  # total losing closes, any exit (displayed)
        # current losing streak: LIVE-only circuit breaker input (reset on a win)
        "consecutive_losses": 0,
        "gross_pnl": 0,  # stored as int (cents * 100) to avoid Decimal in dict[str, int]
        "spy_below_sma200": sess.spy_below_sma200,
        "vix_stress": sess.vix_stress,
        "macro_blackout": is_macro_blackout_day(session_date),
    }


def _apply_regime_playbook(sess: ORBSessionState) -> None:
    """Regime playbook: applied once per session, before any entry or EOD timing is
    computed; always reset (a previous session's playbook never carries over)."""
    _pb_cond, _pb_values = alt_orb.active_playbook(sess.spy_below_sma200, sess.vix_stress)
    sess.rules, _pb_applied = alt_orb.session_rules(_pb_values)
    sess.session_stats["regime_playbook"] = (
        {"condition": _pb_cond, "values": _pb_applied} if _pb_applied else None
    )
    if _pb_cond and not _pb_applied:
        logger.error("regime_playbook_invalid condition=%s values=%s — base rules kept",
                     _pb_cond, _pb_values)
    else:
        logger.info("regime_playbook condition=%s values=%s", _pb_cond or "-",
                    _pb_applied or "-")


async def _start_or_restore_session(
    session_date: date, executor: Executor, session_close: datetime, sess: ORBSessionState
) -> tuple[datetime, asyncio.Task[None] | None] | None:
    """F9: restore an existing frozen session, else build the universe and collect the OR.

    Returns (finalized_at, stream_task), or None when no universe could be built.
    """
    # F9: Restart recovery — check for existing frozen session in DB
    version = f"{alt_orb.ID}.{alt_orb.VERSION}"
    async with _sessions() as db:
        existing_sid = await db.scalar(
            text("""SELECT id FROM orb_sessions
                    WHERE session=:d AND scope=:s AND strategy_version=:v
                      AND frozen_at IS NOT NULL"""),
            {"d": session_date, "s": settings.gate_scope, "v": version},
        )

    if existing_sid:
        return await _session_restore_branch(
            session_date, executor, session_close, existing_sid, session=sess
        )
    _result = await _build_fresh_universe(session_date, executor, session=sess)
    if _result is None:
        return None
    universe, symbols_with_baseline, baseline = _result
    return await _session_or_collection_branch(
        session_date,
        executor,
        session_close,
        universe,
        symbols_with_baseline,
        baseline,
        session=sess,
    )


_macro_calendar_alerted: set[date] = set()


def _check_macro_calendar_coverage(session_date: date) -> None:
    """Warn when the FOMC/CPI/NFP blackout lists are about to run out.

    Past the covered end the macro blackout silently stops applying. Within
    MACRO_CALENDAR_WARN_DAYS of it, log an ERROR and fire the alert (non-blocking), at
    most once per session date. Never raises: the session proceeds either way.
    """
    from app.orb_utilities import MACRO_CALENDAR_WARN_DAYS, macro_calendar_coverage_end

    try:
        end = macro_calendar_coverage_end()
        days_left = (end - session_date).days
        if days_left > MACRO_CALENDAR_WARN_DAYS or session_date in _macro_calendar_alerted:
            return
        _macro_calendar_alerted.add(session_date)
        logger.error(
            "macro_calendar_expiring end=%s days_left=%d — update the FOMC/CPI/NFP lists in "
            "app/orb_utilities.py",
            end,
            days_left,
        )
        from app.alerting import fire  # noqa: PLC0415

        fire(
            "macro_calendar_expiring",
            f"macro blackout calendar coverage ends {end} ({days_left} days); "
            "update FOMC/CPI/NFP dates",
            end=str(end),
            days_left=days_left,
        )
    except Exception as exc:  # noqa: BLE001 — advisory check + alert; must never block a session
        logger.warning("macro_calendar_check_failed err=%s", exc)


# ---------------------------------------------------------------------------
# Main entrypoint  (F5: calendar-driven scheduling)
# ---------------------------------------------------------------------------


def _configure_worker_logging() -> None:
    """Configure structlog + stdlib logging for the orb-worker process.

    The worker runs outside FastAPI, so it configures its own logging.
    Structlog captures all existing logger.info() calls via LoggerFactory.
    httpx INFO logs are suppressed — they flood stdout during market hours
    (~100 lines/minute from reconciliation polling).
    """
    import structlog as _structlog

    _structlog.configure(
        processors=[
            _structlog.contextvars.merge_contextvars,
            _structlog.stdlib.add_log_level,
            _structlog.stdlib.add_logger_name,
            # interpolate %-style args (logger.info("x=%s", v)); without it the values are lost
            _structlog.stdlib.PositionalArgumentsFormatter(),
            _structlog.stdlib.ExtraAdder(),
            _structlog.processors.TimeStamper(fmt="iso"),
            _structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=_structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=_structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("hpack").setLevel(logging.WARNING)


async def _verify_alpaca_at_startup(probe: Executor) -> bool:
    """Verify Alpaca API credentials before market open.

    Retries up to 5 times with 10s delay to handle transient connectivity
    issues at 4–8 AM ET. Hard-exits on 401 (bad keys). Returns True on
    success, False if all attempts fail or keys are invalid.
    """
    for _auth_attempt in range(5):
        try:
            acct = await probe.get_account()
            logger.info(
                "alpaca_connected account=%s equity=%.2f buying_power=%.2f",
                acct.account_number,
                float(acct.equity),
                float(acct.buying_power),
            )
            return True
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                logger.error("alpaca_auth_failed status=401 — invalid ALPACA_KEY_ID/SECRET")
                return False
            logger.warning(
                "alpaca_startup_error status=%d attempt=%d — retrying in 10s",
                exc.response.status_code,
                _auth_attempt + 1,
            )
            await asyncio.sleep(10)
        except Exception as exc:  # noqa: BLE001 — startup probe retries any transient failure
            logger.warning(
                "alpaca_startup_error err=%s attempt=%d — retrying in 10s",
                exc,
                _auth_attempt + 1,
            )
            await asyncio.sleep(10)
    logger.error("alpaca_startup_failed — could not connect after 5 attempts")
    return False


HEALTH_FILE = Path("/tmp/runtime-health")
HEALTH_INTERVAL_SECONDS = 30
RECON_STALE_SECONDS = 120


def _worker_health_status() -> str | None:
    """Liveness verdict; None means unhealthy (the file is not refreshed, the probe fails)."""
    s = _session
    if s is None:
        return "idle"
    if s.last_recon_at is None:
        return "session_starting"
    if (datetime.now(UTC) - s.last_recon_at).total_seconds() > RECON_STALE_SECONDS:
        return None
    return "session_ok"


async def _health_heartbeat(path: Path = HEALTH_FILE) -> None:
    """Refresh the liveness file and heartbeat metric while the worker loop is responsive."""
    from app.alerting import fire  # noqa: PLC0415
    from app.metrics import orb_worker_heartbeat  # noqa: PLC0415

    while True:
        status = _worker_health_status()
        if status is None:
            logger.error("health_stale — periodic reconciliation has not run for >%ds",
                         RECON_STALE_SECONDS)
            fire("health_stale", f"reconciliation has not run for >{RECON_STALE_SECONDS}s "
                         "during a session; positions may be unmonitored")
        else:
            orb_worker_heartbeat.set(datetime.now(UTC).timestamp())
            try:
                path.write_text(f"{datetime.now(UTC).isoformat()} {status}\n")
            except OSError as exc:
                logger.warning("health_write_failed err=%s", exc)
        await asyncio.sleep(HEALTH_INTERVAL_SECONDS)


# ── Single-instance guarantee ─────────────────────────────────────────────────
# Two orb-workers on one account would double every order. Orchestrators can start
# a second one (Kubernetes rolling update, a stuck pod plus its replacement, a manual
# run next to the deployed one), so the worker holds a Postgres session advisory lock
# for its whole life. A second worker waits for the lock and never trades alongside.
WORKER_LOCK_RETRY_SECONDS = 15
WORKER_LOCK_WATCHDOG_SECONDS = 20


class WorkerLockLost(RuntimeError):
    """The lock connection died; Postgres released the lock, so stop trading now."""


def _worker_lock_key() -> str:
    return f"alt-orb-01:orb-worker:{settings.ALTOGUARDA_PAPER_ACCOUNT_ID or 'default'}"


async def _acquire_worker_lock(engine: Any = None) -> Any:
    """Block until this process holds the worker lock; return the holding connection.

    The connection is kept checked out (never returned to the pool) for the life of
    the process: the lock lives exactly as long as that Postgres session.
    """
    if engine is None:
        from app.database import engine as _engine  # noqa: PLC0415

        engine = _engine
    key = _worker_lock_key()
    while True:
        conn = await engine.connect()
        try:
            got = (
                await conn.execute(
                    text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"), {"k": key}
                )
            ).scalar()
        except Exception:
            await conn.close()
            raise
        if got:
            logger.info("worker_lock_acquired key=%s", key)
            return conn
        await conn.close()
        logger.warning(
            "worker_lock_busy key=%s — another orb-worker is running; waiting %ss "
            "(never trading concurrently)", key, WORKER_LOCK_RETRY_SECONDS,
        )
        await asyncio.sleep(WORKER_LOCK_RETRY_SECONDS)


async def _watch_worker_lock(conn: Any) -> None:
    """Return only by raising WorkerLockLost when the lock's session is gone."""
    key = _worker_lock_key()
    while True:
        await asyncio.sleep(WORKER_LOCK_WATCHDOG_SECONDS)
        try:
            held = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                        "AND pid = pg_backend_pid() AND granted"
                    )
                )
            ).scalar()
        except Exception as exc:
            raise WorkerLockLost(f"lock connection failed: {exc!r}") from exc
        if not held:
            raise WorkerLockLost(f"advisory lock {key} no longer held")


# Strong references to every task created on the worker loop until it finishes. The event
# loop keeps only weak references, so a fire-and-forget asyncio.create_task(...) (e.g. a
# lost-ack reconcile or an emergency-close follow-up) could be garbage-collected mid-run.
_live_tasks: set[asyncio.Task[Any]] = set()


def _strong_ref_task_factory(
    loop: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any
) -> asyncio.Task[Any]:
    task: asyncio.Task[Any] = asyncio.Task(coro, loop=loop, **kwargs)
    _live_tasks.add(task)
    task.add_done_callback(_live_tasks.discard)
    return task


async def main() -> None:
    """Main loop — runs every trading day, driven by Alpaca exchange calendar."""
    asyncio.get_running_loop().set_task_factory(_strong_ref_task_factory)
    _configure_worker_logging()

    if not _authorized():
        logger.error("ORB_NOT_AUTHORIZED — check ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED")
        return

    from app.alerting import notify  # noqa: PLC0415
    from app.metrics import orb_worker_lock_held  # noqa: PLC0415

    lock_conn = await _acquire_worker_lock()
    orb_worker_lock_held.set(1)
    _heartbeat = asyncio.create_task(_health_heartbeat(), name="orb-health-heartbeat")
    trading = asyncio.create_task(_main_loop(), name="orb-main-loop")
    watchdog = asyncio.create_task(_watch_worker_lock(lock_conn), name="orb-worker-lock")
    try:
        done, _ = await asyncio.wait({trading, watchdog}, return_when=asyncio.FIRST_COMPLETED)
        if watchdog in done:
            from app.orb_risk import fence_trading  # noqa: PLC0415

            fence_trading()  # before anything awaits: in-flight entry tasks see it
            trading.cancel()
            logger.critical(
                "worker_lock_lost — stopping trading immediately; exiting so the "
                "orchestrator restarts this worker behind the lock"
            )
            await asyncio.gather(trading, return_exceptions=True)
            orb_worker_lock_held.set(0)
            # Awaited (not fire): the process exits right after, so a background
            # delivery could be lost; trading is already stopped, nothing waits on it.
            await notify("worker_lock_lost", "single-instance lock lost; trading stopped, "
                         "worker exiting for restart")
            watchdog.result()  # raises WorkerLockLost → non-zero exit
        trading.result()
    finally:
        orb_worker_lock_held.set(0)
        _heartbeat.cancel()
        watchdog.cancel()
        trading.cancel()
        try:
            await lock_conn.close()
        except Exception as exc:  # noqa: BLE001 — connection already dead; lock is gone either way
            logger.debug("worker_lock_close_failed err=%r", exc)


async def _main_loop() -> None:
    from app.config import TradingMode  # noqa: PLC0415
    from app.execution.alpaca import AlpacaExecutor
    _active_account = (
        settings.ALTOGUARDA_LIVE_ACCOUNT_ID
        if settings.TRADING_MODE == TradingMode.LIVE
        else settings.ALTOGUARDA_PAPER_ACCOUNT_ID
    )
    logger.info(
        "orb_worker_start version=%s.%s feed_config=%s account=%s config_digest=%s mode=%s",
        alt_orb.ID,
        alt_orb.VERSION,
        settings.ALTOGUARDA_PAPER_MARKET_DATA_FEED,
        _active_account,
        alt_orb.config().get("digest", "unknown")[:8],
        settings.TRADING_MODE.value,
    )

    # Separate lightweight executor for calendar/scheduling only.
    # run_session() creates its own executor per session.
    async with AlpacaExecutor(base_url=settings.ALPACA_BASE_URL) as probe:
        if not await _verify_alpaca_at_startup(probe):
            return
        while True:
            now_et = datetime.now(ET)
            today = now_et.date()

            # F5: use Alpaca calendar instead of hardcoded weekday check
            try:
                schedule = await probe.get_session_schedule(today)
            except Exception as exc:  # noqa: BLE001 — scheduler loop guard; retried in 60s
                logger.warning("calendar_fetch_error err=%s — retrying in 60s", exc)
                await asyncio.sleep(60)
                continue

            if schedule is None:
                # Market closed today; wait until next open
                try:
                    next_open = await probe.get_next_market_open(datetime.now(UTC))
                except Exception as exc:  # noqa: BLE001 — scheduler fallback: 1-day wakeup
                    logger.warning(
                        "next_session_schedule_failed err=%s — using 1-day fallback", exc
                    )
                    next_open = _et(today + timedelta(days=1), time(8, 0))
                wakeup = next_open - timedelta(hours=1)
                wait_secs = max((wakeup - datetime.now(UTC)).total_seconds(), 60)
                logger.info(
                    "market_closed date=%s — sleeping %.0fs until pre-market", today, wait_secs
                )
                await _sleep_until(wakeup)
                continue

            market_open = schedule.open_utc
            market_close = schedule.close_utc

            # If past close (+ 10 min buffer), skip to next day
            if datetime.now(UTC) >= market_close + timedelta(minutes=10):
                try:
                    next_open = await probe.get_next_market_open(datetime.now(UTC))
                except Exception as exc:  # noqa: BLE001 — scheduler fallback: 1-day wakeup
                    logger.warning(
                        "next_session_schedule_failed err=%s — using 1-day fallback", exc
                    )
                    next_open = _et(today + timedelta(days=1), time(8, 0))
                wakeup = next_open - timedelta(hours=1)
                wait_secs = max((wakeup - datetime.now(UTC)).total_seconds(), 60)
                logger.info("session_complete — sleeping %.0fs until next pre-market", wait_secs)
                await _sleep_until(wakeup)
                continue

            # If before pre-market prep time (market_open - 90 min), wait
            prep_time = market_open - timedelta(minutes=90)
            if datetime.now(UTC) < prep_time:
                wait_secs = (prep_time - datetime.now(UTC)).total_seconds()
                logger.info("pre_market_wait %.0fs", wait_secs)
                await _sleep_until(prep_time)
                continue

            from app.alerting import fire  # noqa: PLC0415
            from app.metrics import orb_market_session_active, orb_session_errors  # noqa: PLC0415

            orb_market_session_active.set(1)
            try:
                await run_session(today)
            except Exception as exc:  # noqa: BLE001 — top-level session guard; traceback + alert
                logger.exception("session_error date=%s", today)
                orb_session_errors.inc()
                fire("session_error", f"trading session crashed: {exc!r}", date=today)
            finally:
                orb_market_session_active.set(0)

            # After session complete, sleep until next day's pre-market
            try:
                next_open = await probe.get_next_market_open(datetime.now(UTC))
                wakeup = next_open - timedelta(hours=1)
            except Exception as exc:  # noqa: BLE001 — scheduler fallback: sleep 1h and retry
                logger.warning("next_market_open_failed err=%s — sleeping 1h", exc)
                wakeup = datetime.now(UTC) + timedelta(hours=1)
            wait_secs = max((wakeup - datetime.now(UTC)).total_seconds(), 60)
            await _sleep_until(wakeup)


def _start_metrics_server() -> None:
    """Serve this process's Prometheus registry. The orb_* metrics live in the worker
    process; the api's /metrics endpoint is a different process and never saw them."""
    port = int(getattr(settings, "ALTOGUARDA_ORB_METRICS_PORT", 0) or 0)
    if port <= 0:
        return
    try:
        from prometheus_client import start_http_server  # noqa: PLC0415

        start_http_server(port, addr="0.0.0.0")  # noqa: S104 — pod network only
        logger.info("metrics_server_started port=%d", port)
    except Exception as exc:  # noqa: BLE001 — metrics must never stop trading
        logger.warning("metrics_server_failed port=%d err=%r", port, exc)


def run() -> None:
    """Process entrypoint (container `orb-worker` role and `python -m app.orb_worker`)."""
    _start_metrics_server()
    _run_with_sigterm()


def _run_with_sigterm() -> None:
    """Run main() with a clean SIGTERM handler for Kubernetes graceful shutdown.

    Without this, SIGTERM raises KeyboardInterrupt mid-task, skipping position
    state persistence and task cancellation. With it, the event loop stops
    cleanly and asyncio.run() returns normally, allowing __aexit__ cleanup.
    """
    import signal

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def _handle_sigterm() -> None:
        logger.warning("sigterm_received — cancelling all tasks for graceful shutdown")
        # Cancel all tasks; CancelledError propagates up through run_session(),
        # allowing __aexit__ on AlpacaExecutor to close the httpx connection cleanly.
        for task in asyncio.all_tasks(loop):
            task.cancel()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
    loop.add_signal_handler(signal.SIGINT, _handle_sigterm)
    try:
        loop.run_until_complete(main())
    except asyncio.CancelledError:
        logger.info("orb_worker_shutdown — all tasks cancelled cleanly")
    finally:
        loop.close()


if __name__ == "__main__":
    run()
