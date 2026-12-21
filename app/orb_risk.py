"""ORB risk controls — kill switch, daily loss limit, pre-trade account checks,
trading-halt tracking, intraday broker/DB sweep, and session flatten.

Kill switch: single row in orb_controls (id='global'), flipped by an operator:
  entries_halted=true     → no new entry orders (protective stops/exits still allowed)
  flatten_requested=true  → block entries and liquidate all ORB positions

Imports from other orb_* modules are deferred to call time so that orb_entry,
orb_stops and orb_monitor can import this module without a cycle.
"""

from __future__ import annotations

import asyncio
import time as _time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import AccountState, ORBSessionState
from app.orb_utilities import (
    LEVER_CATALYST_VETO,
    LEVER_ELIGIBILITY_EXCLUSION,
    is_macro_blackout_day,
)

logger = structlog.get_logger(__name__)

KILL_SWITCH_MAX_AGE_SECONDS = 2.0
RISK_TICK_SECONDS = 15
SWEEP_EVERY_TICKS = 12  # 12 × 15 s = 3 minutes
REFLATTEN_AFTER_SECONDS = 60
SUSPECTED_HALT_TTL = timedelta(minutes=5)
PDT_MAX_DAYTRADES = 3  # a 4th day trade in 5 business days triggers PDT protection

# Alpaca trading-status codes (CTA/UTP). Q = quotation-only resumption window, not tradable.
HALT_STATUS_CODES = frozenset({"H", "P", "Q"})
RESUME_STATUS_CODES = frozenset({"T"})

_TERMINAL_DB_STATES = ("CLOSED", "CANCELED", "REJECTED")


@dataclass(frozen=True)
class KillSwitch:
    entries_halted: bool = False
    flatten_requested: bool = False
    reason: str = ""


_kill_cache: tuple[float, KillSwitch] | None = None


async def read_kill_switch(max_age: float = KILL_SWITCH_MAX_AGE_SECONDS) -> KillSwitch:
    """Return the operator kill switch. Fails closed for entries if it cannot be read."""
    global _kill_cache
    now = _time.monotonic()
    if _kill_cache is not None and now - _kill_cache[0] <= max_age:
        return _kill_cache[1]
    try:
        async with _sessions() as db:
            row = (
                (
                    await db.execute(
                        text("""SELECT entries_halted, flatten_requested, reason
                                FROM orb_controls WHERE id='global'""")
                    )
                )
                .mappings()
                .one_or_none()
            )
    except Exception as exc:
        logger.error("kill_switch_read_failed err=%s — blocking new entries", exc, exc_info=True)
        return KillSwitch(entries_halted=True, reason="KILL_SWITCH_UNREADABLE")
    ks = (
        KillSwitch(
            entries_halted=bool(row["entries_halted"]),
            flatten_requested=bool(row["flatten_requested"]),
            reason=str(row["reason"] or ""),
        )
        if row
        # Migration 0076 seeds the singleton row; its absence means a broken or tampered
        # database, so entries fail closed (positions are still managed).
        else KillSwitch(entries_halted=True, reason="KILL_SWITCH_ROW_MISSING")
    )
    if row is None:
        logger.error("kill_switch_row_missing — blocking new entries")
    _kill_cache = (now, ks)
    return ks


def _reset_kill_cache() -> None:
    global _kill_cache
    _kill_cache = None


# ── Process fence ─────────────────────────────────────────────────────────────

_trading_fenced = False


def fence_trading() -> None:
    """Called when the single-instance lock is lost: no new entry may reach the broker
    from this process, including tasks already past their own checks."""
    global _trading_fenced
    _trading_fenced = True


def trading_fenced() -> bool:
    return _trading_fenced


# ── Halts ─────────────────────────────────────────────────────────────────────


def is_halted(sess: ORBSessionState, sym: str) -> bool:
    """True if the symbol is halted per the status feed or a recent broker rejection."""
    if sym in sess.halted_symbols:
        return True
    since = sess.suspected_halts.get(sym)
    return since is not None and datetime.now(UTC) - since < SUSPECTED_HALT_TTL


HALT_RESUME_PRINT_MARGIN = timedelta(seconds=5)


async def halt_lifted_by_trading(sess: ORBSessionState, sym: str, executor: Executor) -> bool:
    """Re-verify a halt against the tape: a fresh print means trading has resumed.

    Guards against a missed resume message (stream gap), which would otherwise park an
    emergency close behind a halt that ended long ago.
    """
    from app.orb_signal import _parse_alpaca_ts  # noqa: PLC0415

    if not is_halted(sess, sym):
        return True
    started = sess.halt_started_at.get(sym) or sess.suspected_halts.get(sym)
    if started is None:
        return False  # unknown start: a pre-halt print cannot be told apart from a resume
    try:
        tr = await executor.get_latest_trade(sym, sess.resolved_feed or "iex")
        ts = _parse_alpaca_ts(str(tr.get("t") or ""))
        price = Decimal(str(tr.get("p", 0) or 0))
    except Exception:  # noqa: BLE001 — fail closed: an unreadable print never clears a halt
        return False
    # Only a print AFTER the halt began proves trading resumed; the last pre-halt print
    # stays "fresh" for a minute and must not clear the halt.
    if price <= 0 or ts <= started + HALT_RESUME_PRINT_MARGIN:
        return False
    logger.warning("halt_cleared_by_post_halt_trade sym=%s price=%s trade_ts=%s halt_start=%s"
                   " — resume message missed", sym, price, ts.isoformat(), started.isoformat())
    sess.halted_symbols.discard(sym)
    sess.halt_started_at.pop(sym, None)
    sess.suspected_halts.pop(sym, None)
    return True


def mark_suspected_halt(sess: ORBSessionState, sym: str) -> None:
    """Fallback when the status feed is unavailable: a broker 'halted' rejection."""
    if sym not in sess.suspected_halts:
        logger.warning("halt_suspected sym=%s source=broker_rejection", sym)
    sess.suspected_halts[sym] = datetime.now(UTC)


async def on_trading_status(
    sym: str, code: str, sess: ORBSessionState, executor: Executor
) -> None:
    """Apply a trading-status message from the market-data stream."""
    if code in HALT_STATUS_CODES:
        if sym not in sess.halted_symbols:
            logger.warning("trading_halt sym=%s code=%s", sym, code)
            sess.halt_started_at[sym] = datetime.now(UTC)
        sess.halted_symbols.add(sym)
        return
    if code in RESUME_STATUS_CODES and (sym in sess.halted_symbols or sym in sess.suspected_halts):
        sess.halted_symbols.discard(sym)
        sess.halt_started_at.pop(sym, None)
        sess.suspected_halts.pop(sym, None)
        logger.warning("trading_resumed sym=%s — re-checking protection", sym)
        from app.orb_monitor import reconcile_position

        for pid, pos in list(sess.active_positions.items()):
            if pos.symbol == sym and not pos.is_terminal():
                asyncio.create_task(
                    reconcile_position(pid, executor, session=sess),
                    name=f"resume-reconcile-{pid[:8]}",
                )


# ── Pre-trade checks ──────────────────────────────────────────────────────────


def _pdt_blocked(account: AccountState) -> bool:
    try:
        threshold = Decimal(settings.ALTOGUARDA_PDT_MIN_EQUITY_USD)
    except (InvalidOperation, TypeError, ValueError):
        threshold = Decimal("25000")
    if account.equity >= threshold:
        return False
    # Every ORB trade is closed the same day, so each entry becomes a day trade.
    return account.pattern_day_trader or account.daytrade_count >= PDT_MAX_DAYTRADES


def _open_position_count(sess: ORBSessionState) -> int:
    return sum(1 for p in sess.active_positions.values() if not p.is_terminal())


# Degraded reasons that only concern the unrealized P&L of open positions. When the
# session holds no open position, unrealized P&L is 0 by construction (_refresh_unrealized
# sums only non-terminal session positions), so such staleness cannot hide a loss.
_UNREALIZED_ONLY_DEGRADED = frozenset({"RISK_DATA_STALE"})


def entry_blocking_degraded_reason(
    sess: ORBSessionState, entering_position_id: str | None = None
) -> str:
    """The risk_degraded reasons that block a new entry ("" = none).

    RISK_DATA_STALE (the broker positions read behind unrealized P&L keeps failing) does
    not block while the session is flat: with no open position, unrealized P&L is known
    to be 0, and realized P&L, the daily loss limit, the kill switch and halts are all
    evaluated independently of it. Any non-terminal position (RESERVED, SUBMITTED,
    RECOVERING, PROTECTED, EXITING) other than `entering_position_id` (the entry being
    gated, already registered in the session) keeps it blocking. Every other degraded
    reason (RISK_MONITOR_FAILING: the risk tick itself, including the kill switch read,
    is failing) always blocks.
    """
    reasons = set(sess.risk_degraded) or {
        r for r in sess.risk_degraded_reason.split(",") if r
    }
    if not reasons:
        return ""
    flat = not any(
        not p.is_terminal()
        for pid, p in sess.active_positions.items()
        if pid != entering_position_id
    )
    if flat:
        reasons -= _UNREALIZED_ONLY_DEGRADED
    return ",".join(sorted(reasons))


ELIGIBILITY_EXCLUDED = "ELIGIBILITY_EXCLUDED"


CATALYST_VETO = "CATALYST_VETO"


def catalyst_veto_rejection_reason(reasons: Any) -> str:
    """Signal rejection reason for the alt-agi catalyst_veto lever (skip-only):
    "CATALYST_VETO:<reason>[,<reason>...]" (alt-agi codes, sorted) or bare
    "CATALYST_VETO". Persisted as orb_signals.decision like ELIGIBILITY_EXCLUDED."""
    try:
        codes = sorted({str(r) for r in reasons if str(r)})
    except TypeError:
        codes = []
    return f"{CATALYST_VETO}:{','.join(codes)}" if codes else CATALYST_VETO


def eligibility_rejection_reason(reasons: Any) -> str:
    """Signal rejection reason for the alt-agi eligibility_exclusion lever (a veto).

    "ELIGIBILITY_EXCLUDED:<reason>[,<reason>...]" (alt-agi reason codes, sorted), or
    bare "ELIGIBILITY_EXCLUDED" when alt-agi gave none. Persisted as orb_signals.decision
    by process_breakout_signal, so alt-agi can count its vetoes per reason.

    The counterfactual outcome of this lever is unknown: the trade never happened, so
    there is no realised P&L to compare against. alt-agi treats it as not yet
    measurable (a later phase can replay the skipped breakout from bars).
    """
    try:
        codes = sorted({str(r) for r in reasons if str(r)})
    except TypeError:
        codes = []
    return f"{ELIGIBILITY_EXCLUDED}:{','.join(codes)}" if codes else ELIGIBILITY_EXCLUDED


async def check_entry_allowed(
    sym: str, account: AccountState, sess: ORBSessionState
) -> str | None:
    """Return a rejection reason if a new entry order must not be sent, else None."""
    _macro_event = is_macro_blackout_day(sess.session_date)
    if _macro_event:
        return _macro_event
    if sess.entries_halt_reason:
        return sess.entries_halt_reason
    _degraded = entry_blocking_degraded_reason(sess)
    if _degraded:
        # Loss-limit inputs are stale: fail closed until they flow again.
        return _degraded
    ks = await read_kill_switch()
    if ks.entries_halted or ks.flatten_requested:
        return "KILL_SWITCH"
    if is_halted(sess, sym):
        return "SYMBOL_HALTED"
    _elig = getattr(sess, "eligibility_excluded", None)
    if (
        isinstance(_elig, dict)
        and sym in _elig
        and LEVER_ELIGIBILITY_EXCLUSION not in sess.agi_levers_disabled
    ):
        logger.info("entry_refused_eligibility sym=%s reasons=%s", sym, ",".join(_elig[sym]))
        return eligibility_rejection_reason(_elig[sym])
    _cat = getattr(sess, "catalyst_vetoed", None)
    if (
        isinstance(_cat, dict)
        and sym in _cat
        and LEVER_CATALYST_VETO not in sess.agi_levers_disabled
    ):
        logger.info("entry_refused_catalyst_veto sym=%s reasons=%s", sym, ",".join(_cat[sym]))
        return catalyst_veto_rejection_reason(_cat[sym])
    if account.trading_blocked or account.account_blocked:
        return "ACCOUNT_BLOCKED"
    if _pdt_blocked(account):
        return "PDT_PROTECTION"
    if _open_position_count(sess) >= settings.ALTOGUARDA_ORB_MAX_OPEN_POSITIONS:
        return "MAX_OPEN_POSITIONS"
    return None


def session_pnl(sess: ORBSessionState) -> Decimal:
    """Realized plus broker-reported unrealized P&L for the session's positions."""
    return sess.realized_pnl + sess.unrealized_pnl


def daily_loss_breached(sess: ORBSessionState, realized_only: bool = False) -> bool:
    """realized_only: the unrealized figure could not be refreshed. It may still contain
    losses that have since been realized (a stop filled), so adding it would count them
    twice and could trigger a false, sticky flatten."""
    from app.orb_signal import _check_daily_loss_limit

    pnl = sess.realized_pnl if realized_only else session_pnl(sess)
    # Only a real breach flattens; a misconfigured limit blocks entries via the gate.
    return _check_daily_loss_limit(pnl) == "DAILY_LOSS_LIMIT_REACHED"


# ── Flatten ───────────────────────────────────────────────────────────────────


async def flatten_session(executor: Executor, sess: ORBSessionState, reason: str) -> None:
    """Block entries for the rest of the session and liquidate every ORB position."""
    from app.orb_eod import eod_liquidation

    if not sess.entries_halt_reason:
        sess.entries_halt_reason = reason
    sess.new_entries_open = False
    for task in list(sess.pending_confirmations.values()):
        task.cancel()
    sess.pending_confirmations.clear()
    sess.last_flatten_at = datetime.now(UTC)
    logger.error(
        "session_flatten reason=%s realized=%s unrealized=%s",
        reason, sess.realized_pnl, sess.unrealized_pnl,
    )
    from app.alerting import notify  # noqa: PLC0415

    # Alert in the background: a slow webhook must not delay the liquidation.
    async def _send_alert() -> None:
        await notify("session_flatten", f"flattening all positions: {reason}",
                     realized=sess.realized_pnl, unrealized=sess.unrealized_pnl)

    from app.desk_events import emit as desk_emit  # noqa: PLC0415

    desk_emit("session.halt", sess.session_date, kind="flatten", reason=reason,
              realized_pnl=sess.realized_pnl, unrealized_pnl=sess.unrealized_pnl)
    _alert = asyncio.create_task(_send_alert(), name="orb-flatten-alert")
    sess.background_tasks.add(_alert)
    _alert.add_done_callback(sess.background_tasks.discard)
    if sess.session_id:
        try:
            await eod_liquidation(sess.session_id, executor, session=sess)
        finally:
            # A flatten, once decided, completes: keep liquidating until flat even if the
            # trigger clears (P&L recovers, operator resets the flag) — a failed exit must
            # not leave a position without a stop until EOD.
            if sess.flatten_task is None or sess.flatten_task.done():
                sess.flatten_task = asyncio.create_task(
                    _flatten_until_flat(executor, sess), name="orb-flatten-until-flat")
                sess.background_tasks.add(sess.flatten_task)
                sess.flatten_task.add_done_callback(sess.background_tasks.discard)


FLATTEN_RETRY_SECONDS = 45


async def _flatten_until_flat(executor: Executor, sess: ORBSessionState) -> None:
    from app.orb_eod import _still_held_positions, eod_liquidation  # noqa: PLC0415

    while True:
        await asyncio.sleep(FLATTEN_RETRY_SECONDS)
        try:
            still = await _still_held_positions(sess.session_id, executor, session=sess)
        except Exception as exc:
            logger.warning("flatten_verify_failed err=%r — retrying", exc, exc_info=True)
            continue
        if not still:
            logger.info("flatten_complete — no strategy position held")
            return
        logger.error("flatten_not_complete positions=%s — retrying liquidation",
                     [(s, q) for _, s, q in still])
        try:
            await eod_liquidation(sess.session_id, executor, session=sess)
        except Exception as exc:
            logger.error("flatten_retry_failed err=%r", exc, exc_info=True)


# ── Monitor loop ──────────────────────────────────────────────────────────────


async def _refresh_unrealized(executor: Executor, sess: ORBSessionState) -> list[dict[str, Any]]:
    positions = await executor.get_all_positions()
    orb_syms = {p.symbol for p in sess.active_positions.values() if not p.is_terminal()}
    total = Decimal("0")
    for p in positions:
        if p.get("symbol") in orb_syms:
            total += Decimal(str(p.get("unrealized_pl") or "0"))
    sess.unrealized_pnl = total
    return positions


UNREALIZED_STALE_SECONDS = 60
RISK_TICK_FAILURES_BEFORE_BLOCK = 3


async def _set_risk_degraded(sess: ORBSessionState, reason: str) -> None:
    from app.alerting import fire  # noqa: PLC0415

    if reason not in sess.risk_degraded:
        sess.risk_degraded.add(reason)
        sess.risk_degraded_reason = ",".join(sorted(sess.risk_degraded))
        logger.error("risk_degraded reason=%s — new entries blocked until risk data recovers",
                     reason)
        fire("risk_degraded", f"new entries blocked: {reason}")
        from app.desk_events import emit as desk_emit  # noqa: PLC0415

        desk_emit("session.halt", sess.session_date, kind="entries_blocked", reason=reason)


def _clear_risk_degraded(sess: ORBSessionState, reason: str) -> None:
    """Clear one degraded reason; entries stay blocked while any other remains."""
    if reason in sess.risk_degraded:
        sess.risk_degraded.discard(reason)
        sess.risk_degraded_reason = ",".join(sorted(sess.risk_degraded))
        logger.warning("risk_recovered reason=%s remaining=%s", reason,
                       sess.risk_degraded_reason or "none")


async def risk_tick(executor: Executor, sess: ORBSessionState) -> None:
    """One evaluation of the kill switch and the daily loss limit.

    The unrealized refresh can fail (broker outage); the realized part of the limit is
    still evaluated, and stale unrealized data blocks new entries (fail closed) instead
    of silently disabling the limit.
    """
    ks = await read_kill_switch(max_age=0)
    try:
        positions = await _refresh_unrealized(executor, sess)
        sess.unrealized_fresh_at = datetime.now(UTC)
        unrealized_ok = True
        _clear_risk_degraded(sess, "RISK_DATA_STALE")
    except Exception as exc:  # noqa: BLE001 — broker outage expected; handled fail-closed below
        positions = []
        unrealized_ok = False
        fresh = sess.unrealized_fresh_at
        age = (datetime.now(UTC) - fresh).total_seconds() if fresh else float("inf")
        logger.warning("unrealized_refresh_failed err=%s age=%.0fs — evaluating realized P&L",
                       exc, age)
        if age > UNREALIZED_STALE_SECONDS:
            await _set_risk_degraded(sess, "RISK_DATA_STALE")

    reason: str | None = None
    if ks.flatten_requested:
        reason = f"KILL_SWITCH_FLATTEN:{ks.reason[:40]}" if ks.reason else "KILL_SWITCH_FLATTEN"
    elif daily_loss_breached(sess, realized_only=not unrealized_ok):
        reason = "DAILY_LOSS_LIMIT_FLATTEN"
    if reason is None:
        return

    has_exposure = any(not p.is_terminal() for p in sess.active_positions.values()) or any(
        p.get("symbol") in {a.symbol for a in sess.active_positions.values()} for p in positions
    )
    recently = sess.last_flatten_at is not None and (
        datetime.now(UTC) - sess.last_flatten_at
    ).total_seconds() < REFLATTEN_AFTER_SECONDS
    if not has_exposure:
        if not sess.entries_halt_reason:
            sess.entries_halt_reason = reason
            sess.new_entries_open = False
            logger.error("entries_blocked reason=%s — no open exposure", reason)
        return
    if recently:
        return
    await flatten_session(executor, sess, reason)


async def _cancel_sweep_residual_orders(
    executor: Executor, touched: set[str], active: set[str]
) -> None:
    """Cancel open orders on symbols ORB traded today that no longer have a live position."""
    try:
        open_orders = await executor.get_all_orders(status="open", limit=500)
    except Exception as exc:  # noqa: BLE001 — sweep is best-effort; the next sweep retries
        logger.warning("sweep_orders_fetch_failed err=%s", exc)
        open_orders = []
    for o in open_orders:
        sym = o.get("symbol")
        if sym in touched and sym not in active:
            oid = o.get("id", "")
            logger.error("sweep_residual_order sym=%s side=%s id=%s — canceling",
                         sym, o.get("side"), oid[:8])
            try:
                await executor.cancel_order(oid)
            except Exception as exc:
                # Kept broad: one failed cancel must not abort the rest of the sweep.
                logger.error("sweep_cancel_failed sym=%s err=%s", sym, exc, exc_info=True)


async def _close_untracked_position(
    executor: Executor, sess: ORBSessionState, sym: str, qty: int
) -> None:
    """Close (or alert on) one broker position ORB traded today that the DB does not track."""
    sess.short_cover_attempted.add(sym)
    kind = "short" if qty < 0 else "orphan_long"
    from app.alerting import fire  # noqa: PLC0415

    if qty > 0 and not settings.ALTOGUARDA_ORB_ACCOUNT_DEDICATED:
        logger.critical("sweep_untracked_long_not_sold sym=%s qty=%d — shared account; "
                        "review manually", sym, qty)
        fire("orphan_long", f"{sym}: {qty} untracked shares (shared account — "
                     "not sold)", symbol=sym, qty=qty)
        return
    fire("sweep_close", f"{sym}: closing untracked {kind} position qty={qty}",
                 symbol=sym, qty=qty)
    logger.error("sweep_untracked_position sym=%s qty=%d kind=%s — closing", sym, qty, kind)
    try:
        ok = await executor.close_position(sym)
        if not ok:
            logger.error("sweep_close_rejected sym=%s — MANUAL ACTION", sym)
    except Exception as exc:
        # Kept broad: one failed close must not abort the rest of the sweep.
        logger.error("sweep_close_failed sym=%s err=%s — MANUAL ACTION", sym, exc, exc_info=True)


async def _close_untracked_positions(
    executor: Executor,
    sess: ORBSessionState,
    broker_qty: dict[str, int],
    touched: set[str],
    active: set[str],
) -> None:
    """Close shorts / orphan longs on touched symbols (once per symbol per session)."""
    for sym, qty in broker_qty.items():
        if sym not in touched or qty == 0:
            continue
        if qty > 0 and sym in active:
            continue
        if sym in sess.short_cover_attempted:
            continue
        await _close_untracked_position(executor, sess, sym, qty)


async def _reconcile_db_ahead_of_broker(
    rows: Sequence[Any], broker_qty: dict[str, int], executor: Executor, sess: ORBSessionState
) -> None:
    """Reconcile live DB positions the broker reports flat."""
    from app.orb_monitor import reconcile_position

    for r in rows:
        if r["state"] in _TERMINAL_DB_STATES or int(r["actual_quantity"] or 0) <= 0:
            continue
        if broker_qty.get(r["symbol"], 0) <= 0:
            logger.warning("sweep_db_ahead_of_broker pid=%s sym=%s — reconciling",
                           r["id"][:8], r["symbol"])
            await reconcile_position(r["id"], executor, session=sess)


async def intraday_sweep(executor: Executor, sess: ORBSessionState) -> None:
    """Compare broker state with the DB for symbols ORB traded today and repair drift.

    Only symbols with an orb_positions row in this session are touched — other
    holdings in the account are never sold.
    """
    if not sess.session_id:
        return
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""SELECT id, symbol, state, actual_quantity
                            FROM orb_positions WHERE session_id=:sid"""),
                    {"sid": sess.session_id},
                )
            )
            .mappings()
            .all()
        )
    if not rows:
        return
    touched = {r["symbol"] for r in rows}
    active = {r["symbol"] for r in rows if r["state"] not in _TERMINAL_DB_STATES}

    broker_qty: dict[str, int] = {}
    for bp in await executor.get_all_positions():
        sym = bp.get("symbol")
        if sym:
            broker_qty[sym] = int(float(bp.get("qty", 0) or 0))

    await _cancel_sweep_residual_orders(executor, touched, active)
    await _close_untracked_positions(executor, sess, broker_qty, touched, active)
    await _reconcile_db_ahead_of_broker(rows, broker_qty, executor, sess)


async def risk_monitor_loop(executor: Executor, sess: ORBSessionState) -> None:
    """Background task: risk tick every 15 s, broker/DB sweep every 3 minutes."""
    tick = 0
    while True:
        try:
            await asyncio.sleep(RISK_TICK_SECONDS)
            tick += 1
            try:
                await risk_tick(executor, sess)
                sess.risk_tick_failures = 0
                _clear_risk_degraded(sess, "RISK_MONITOR_FAILING")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                sess.risk_tick_failures += 1
                logger.error("risk_tick_failed err=%s consecutive=%d", exc,
                             sess.risk_tick_failures, exc_info=True)
                if sess.risk_tick_failures >= RISK_TICK_FAILURES_BEFORE_BLOCK:
                    await _set_risk_degraded(sess, "RISK_MONITOR_FAILING")
            if tick % SWEEP_EVERY_TICKS == 0:
                try:
                    await intraday_sweep(executor, sess)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("intraday_sweep_failed err=%s", exc, exc_info=True)
        except asyncio.CancelledError:
            return
