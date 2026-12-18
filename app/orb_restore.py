"""ORB session restore — F9 restart path and broker state reconciliation."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings

# Cross-module function imports — deferred to avoid circular imports at load time
# These are resolved at call time via the lazy import pattern below
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import (
    BreakoutCallback,
    ORBPosition,
    ORBPositionState,
    ORBSessionState,
)
from app.orb_entry import _cancel_if_unfilled, on_breakout_handler
from app.orb_monitor import _handle_order_terminal, handle_fill
from app.orb_or_collection import _fetch_intel_tiers_at_freeze
from app.orb_risk import on_trading_status
from app.orb_utilities import (
    LEVER_CATALYST_VETO,
    LEVER_ELIGIBILITY_EXCLUSION,
    ORDER_DEAD_STATUSES,
    classify_exit,
    trailing_losing_streak,
)
from app.research import alt_orb
from app.services.orb_snapshot import candidate_content_digest, candidate_snap_id

logger = __import__("structlog").get_logger(__name__)

_UNFILLED_LIVE_STATUSES = ("new", "accepted", "pending_new", "held")


def _sess() -> ORBSessionState:
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


async def _reconcile_broker_state(
    executor: Executor, session_id: str, session: ORBSessionState | None = None
) -> None:
    """On container restart, reconcile each active position against the broker.

    For every orb_position not yet closed/canceled/rejected, fetch the entry order.
    If it filled (fully or partially), trigger handle_fill() to ensure
    the stop-market is submitted.  This guarantees protection is not lost across restarts.
    """
    sess = session if session is not None else _sess()
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""SELECT p.id, p.symbol, p.broker_order_id, p.stop_order_id, p.state,
                           p.submitted_at, p.actual_quantity,
                           COALESCE((c.payload->>'is_retest')::boolean, false) AS is_retest
                    FROM orb_positions p
                    LEFT JOIN orb_commands c
                           ON c.position_id=p.id AND c.command_type='ENTRY'
                    WHERE p.session_id=:sid
                      AND p.state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
                    {"sid": session_id},
                )
            )
            .mappings()
            .all()
        )

    default_ttl = int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
    retest_ttl = int(alt_orb.RULE_MANIFEST["entry_retest_ttl_seconds"][0])

    for p in rows:
        bid = p.get("broker_order_id")
        if p.get("state") == "RESERVED":
            try:
                await _resolve_reserved_after_restart(p["id"], p["symbol"], executor, sess)
            except Exception as exc:
                # one row's failure must not abort the restart or skip later positions;
                # EOD still cancels a RESERVED row that is left behind
                logger.error("restore_reserved_resolve_failed symbol=%s err=%s",
                             p["symbol"], exc, exc_info=True)
                # fail closed: an entry order may be live at the broker for this symbol,
                # so it must not be tradeable again this session (EOD re-checks the row)
                sess.session_entries.add(p["symbol"])
            continue
        if not bid:
            continue
        try:
            os = await executor.get_order_state_by_broker_id(bid)
            if os is None:
                continue
            # Skip EXITING positions: they already have a market exit live at the broker.
            # Replaying the entry fill would re-submit a protective stop, creating a double sell.
            if p.get("state") == "EXITING":
                logger.info("reconcile_skip_exiting symbol=%s — market exit already live", p["symbol"])
                continue
            if os.status in ("filled", "partially_filled") and os.filled_qty > 0 and os.avg_price:
                await handle_fill(
                    {
                        "order": {"id": bid},
                        "qty": str(os.filled_qty),
                        "price": str(os.avg_price),
                    },
                    executor,
                    session=sess,
                )
            elif os.status in ORDER_DEAD_STATUSES:
                await _handle_order_terminal(bid, os.status, executor, session=sess)
            elif os.status in _UNFILLED_LIVE_STATUSES and os.filled_qty == 0 and (
                p.get("state") == "SUBMITTED"
                # Bracket entries are marked PROTECTED at submission, before any fill.
                or (p.get("state") == "PROTECTED" and int(p.get("actual_quantity") or 0) == 0)
            ):
                # Still pending at restart — re-arm the cancel TTL task.
                # If TTL already elapsed, cancel immediately; otherwise schedule for remainder.
                ttl = retest_ttl if p.get("is_retest") else default_ttl
                submitted_at = p.get("submitted_at")
                elapsed = (
                    (datetime.now(UTC) - submitted_at).total_seconds()
                    if submitted_at
                    else ttl + 1
                )
                remaining_ttl = max(0, int(ttl - elapsed))
                position_id = p["id"]
                sym = p["symbol"]
                asyncio.create_task(
                    _cancel_if_unfilled(
                        position_id, bid, sym, executor, ttl=remaining_ttl, session=sess
                    ),
                    name=f"restart-ttl-{position_id[:8]}",
                )
                logger.info(
                    "restart_rearm_cancel symbol=%s elapsed=%.0fs remaining_ttl=%ds",
                    sym,
                    elapsed,
                    remaining_ttl,
                )
        except Exception as exc:  # one position's failure must not skip the rest
            logger.warning("reconcile_failed symbol=%s err=%s", p["symbol"], exc, exc_info=True)


RESERVED_LOOKUP_ATTEMPTS = 5
RESERVED_LOOKUP_RETRY_SECONDS = 10


async def _resolve_reserved_after_restart(
    position_id: str, sym: str, executor: Executor, sess: ORBSessionState,
    _in_retry: bool = False,
    _pre_blocked: bool | None = None,
) -> None:
    """A RESERVED row means the process died around submit_entry. Ask the broker.

    Order found → RECOVERING (reconcile adopts it via the deterministic client_order_id).
    No order → CANCELED and the reservation is released so the symbol can re-arm.
    """
    # Whether the symbol was already blocked for another reason (e.g. an earlier closed
    # attempt) — only a block added here may be released here.
    pre_blocked = (sym in sess.session_entries) if _pre_blocked is None else _pre_blocked
    os = None
    for attempt in range(RESERVED_LOOKUP_ATTEMPTS if _in_retry else 1):
        try:
            os = await executor.get_order_state(position_id)
            break
        except Exception as exc:  # noqa: BLE001 — any lookup failure blocks the symbol and retries
            # The entry may be live at the broker (crash mid-POST). Block the symbol so a
            # new breakout cannot submit a second entry, and keep asking.
            sess.session_entries.add(sym)
            logger.warning("restart_reserved_lookup_failed symbol=%s attempt=%d err=%s",
                           sym, attempt + 1, exc)
            if _in_retry and attempt + 1 == RESERVED_LOOKUP_ATTEMPTS:
                logger.error("restart_reserved_unresolved symbol=%s — symbol stays blocked; "
                             "EOD re-checks the broker before releasing it", sym)
                return
            if not _in_retry:
                # Retry in the background: startup (stream start) must not wait on this.
                sess.reserved_retry_tasks.add(asyncio.create_task(
                    _resolve_reserved_after_restart(position_id, sym, executor, sess,
                                                    _in_retry=True, _pre_blocked=pre_blocked),
                    name=f"reserved-retry-{position_id[:8]}",
                ))
                return
            await asyncio.sleep(RESERVED_LOOKUP_RETRY_SECONDS)
    async with _sessions.begin() as db:
        if os is not None:
            await db.execute(
                text("""UPDATE orb_positions SET state='RECOVERING', broker_order_id=:bid
                        WHERE id=:pid AND state='RESERVED'"""),
                {"pid": position_id, "bid": os.broker_order_id},
            )
        else:
            await db.execute(
                text("""UPDATE orb_positions SET state='CANCELED', closed_at=now()
                        WHERE id=:pid AND state='RESERVED'"""),
                {"pid": position_id},
            )
            await db.execute(
                text("""UPDATE orb_reservations SET state='RELEASED', released_at=now()
                        WHERE position_id=:pid AND state!='RELEASED'"""),
                {"pid": position_id},
            )
    pos = sess.active_positions.get(position_id)
    if os is not None:
        logger.warning("restart_reserved_found_at_broker symbol=%s — recovering", sym)
        sess.session_entries.add(sym)
        if pos is not None:
            pos.broker_order_id = os.broker_order_id
            pos.transition(ORBPositionState.RECOVERING)
        from app.orb_monitor import reconcile_position

        await reconcile_position(position_id, executor, session=sess)
    else:
        logger.info("restart_reserved_never_submitted symbol=%s — canceled", sym)
        if pos is not None:
            pos.transition(ORBPositionState.CANCELED)
        # Release only the block a failed lookup set above.
        if not pre_blocked:
            sess.session_entries.discard(sym)


_CANDIDATE_DECIMAL_FIELDS = frozenset({
    "or_open",
    "or_high",
    "or_low",
    "or_close",
    "rvol",
    "atr14",
    "entry_limit",
    "stop_reference",
    "prior_close",
})


async def _restore_session_state_from_db(
    existing_sid: str, session: ORBSessionState | None = None
) -> None:
    """Restore candidates, positions, and session stats from DB into sess.

    Single DB session for all three queries to avoid multiple round-trips.
    Modifies sess.candidates, active_positions, session_entries, session_stats.
    """
    sess = session if session is not None else _sess()
    async with _sessions() as db:
        await _restore_candidates(db, existing_sid, sess)
        await _restore_positions(db, existing_sid, sess)
        await _restore_stats_and_pnl(db, existing_sid, sess)
        await _restore_universe_source(db, existing_sid, sess)
        await _restore_eligibility(db, existing_sid, sess)
        await _restore_catalyst_veto(db, existing_sid, sess)
        await _restore_regime_playbook(db, existing_sid, sess)


async def _restore_candidates(db: AsyncSession, existing_sid: str, sess: ORBSessionState) -> None:
    """Restore candidates with OR data and ETF floor flag (appended in rvol_rank order)."""
    rows = (
        (
            await db.execute(
                text("""SELECT o.symbol, o.asset_id, o.or_open, o.or_high, o.or_low,
                       o.or_close, o.or_volume, o.liquidity_volume, o.rvol, o.rvol_rank,
                       o.is_bullish, o.atr14, o.entry_limit, o.stop_reference,
                       u.prior_close,
                       COALESCE(u.source, 'scan') AS universe_source
                FROM   orb_opening_ranges o
                LEFT JOIN orb_universe u
                       ON u.session_id=o.session_id AND u.symbol=o.symbol
                WHERE  o.session_id=:sid ORDER BY o.rvol_rank"""),
                {"sid": existing_sid},
            )
        )
        .mappings()
        .all()
    )
    for r in rows:
        cand: dict[str, Any] = {
            k: (Decimal(str(v)) if k in _CANDIDATE_DECIMAL_FIELDS and v is not None else v)
            for k, v in r.items()
            if k != "universe_source"
        }
        cand["is_etf_floor"] = r.get("universe_source") == "etf_floor"
        sess.candidates.append(cand)


async def _restore_positions(db: AsyncSession, existing_sid: str, sess: ORBSessionState) -> None:
    """Restore active positions, session entries and per-symbol re-arm counts."""
    pos_rows = (
        (
            await db.execute(
                text("""SELECT symbol, broker_order_id, state, actual_quantity, stop_order_id, id,
                       actual_avg_entry, actual_stop_price
                FROM orb_positions WHERE session_id=:sid"""),
                {"sid": existing_sid},
            )
        )
        .mappings()
        .all()
    )
    for p in pos_rows:
        # Position IDs are derived from (session, symbol, attempt); the next attempt
        # index is the number of rows already written for the symbol. Without this a
        # re-arm after restart computes attempt 0 again and collides with the old row.
        sess.session_rearm_count[p["symbol"]] = sess.session_rearm_count.get(p["symbol"], 0) + 1
        if p["state"] not in ("CANDIDATE", "RESERVED"):
            # RESERVED means the entry was never submitted to the broker (crashed between
            # _insert_entry_to_db and executor.submit_entry). Excluding it from
            # session_entries allows a fresh breakout attempt after restart instead
            # of silently blocking the symbol for the rest of the session.
            sess.session_entries.add(p["symbol"])
        if p["state"] not in ("CLOSED", "CANCELED", "REJECTED"):
            pos = _restored_position(p, existing_sid)
            if pos is not None:
                sess.active_positions[p["id"]] = pos


def _restored_position(p: Any, existing_sid: str) -> ORBPosition | None:
    """Build the in-memory ORBPosition for a non-terminal row (None for an unknown state)."""
    try:
        _state = ORBPositionState(p["state"])
    except ValueError:
        # unknown / legacy state (e.g. CANDIDATE): never crash the restart
        logger.warning("restore_unknown_position_state id=%s state=%s — skipped",
                       p["id"], p["state"])
        return None
    return ORBPosition(
        position_id=p["id"],
        symbol=p["symbol"],
        state=_state,
        broker_order_id=p["broker_order_id"] or "",
        stop_order_id=p["stop_order_id"] or "",
        actual_quantity=int(p["actual_quantity"] or 0),
        # Restore actual fill prices so _check_and_move_breakeven
        # doesn't compute breakeven stop against $0 after restart
        actual_avg_entry=Decimal(str(p.get("actual_avg_entry") or 0)),
        actual_stop_price=Decimal(str(p.get("actual_stop_price") or 0)) if p.get("actual_stop_price") else None,
        session_id=existing_sid,
    )


async def _restore_stats_and_pnl(db: AsyncSession, existing_sid: str, sess: ORBSessionState) -> None:
    """Restore session_stats counters, the losing streak and realized_pnl."""
    stat_rows = (
        (
            await db.execute(
                # sell_types: which sell command types exist for the position. The
                # broker fills are not stored, so the restored exit counter uses the
                # same priority as classify_exit (EXIT > EMERGENCY_EXIT > STOP).
                text("""SELECT p.state, p.realized_pnl_usd, p.actual_quantity, p.closed_at,
                               array_remove(array_agg(DISTINCT c.command_type)
                                 FILTER (WHERE c.command_type IN
                                   ('STOP', 'EXIT', 'EMERGENCY_EXIT', 'TARGET')),
                                 NULL) AS sell_types
                        FROM orb_positions p
                        LEFT JOIN orb_commands c ON c.position_id = p.id
                        WHERE p.session_id=:sid AND p.state NOT IN ('CANDIDATE')
                        GROUP BY p.id, p.state, p.realized_pnl_usd, p.actual_quantity,
                                 p.closed_at
                        ORDER BY p.closed_at NULLS LAST, p.id"""),
                {"sid": existing_sid},
            )
        )
        .mappings()
        .all()
    )
    closes: list[tuple[datetime | None, Decimal, int]] = []
    for sr in stat_rows:
        close = _count_stat_row(sr, sess)
        if close is not None:
            closes.append(close)
    # Losing streak (LIVE-only circuit breaker input) from the closes in close order.
    # Sorted here too, so the result never depends on the row order the DB returned.
    _epoch = datetime.min.replace(tzinfo=UTC)
    closes.sort(key=lambda c: c[0] or _epoch)
    sess.session_stats["consecutive_losses"] = trailing_losing_streak(
        (pnl, bought) for _, pnl, bought in closes
    )
    # Restore realized_pnl from gross_pnl so the daily loss limit is correctly enforced
    # after a crash-restart mid-session. Without this, sess.realized_pnl stays at Decimal("0")
    # and the system can take additional trades beyond what the daily loss limit should allow.
    # gross_pnl is int(round(pnl_usd * 100)) — divide by 100 to get USD Decimal
    _gross_cents = sess.session_stats.get("gross_pnl", 0)
    sess.realized_pnl = Decimal(str(_gross_cents)) / Decimal("100")


def _count_stat_row(
    sr: Any, sess: ORBSessionState
) -> tuple[datetime | None, Decimal, int] | None:
    """Add one position row to the session_stats counters; return its close if it had P&L."""
    stats = sess.session_stats
    stats["attempted"] = stats.get("attempted", 0) + 1
    # An entry that never filled (e.g. a TTL-cancelled limit) closes with 0 shares:
    # it is neither a fill nor an exit. actual_quantity = shares bought (set at close).
    bought = int(sr.get("actual_quantity") or 0)
    if sr["state"] in ("PROTECTED", "EXITING") or (sr["state"] == "CLOSED" and bought > 0):
        stats["filled"] = stats.get("filled", 0) + 1
    if not (sr["state"] == "CLOSED" and bought > 0 and sr.get("realized_pnl_usd") is not None):
        return None
    pnl = Decimal(str(sr["realized_pnl_usd"]))
    stats["gross_pnl"] = stats.get("gross_pnl", 0) + int(round(pnl * 100))
    reason = classify_exit({t: 1 for t in (sr.get("sell_types") or [])})
    stats[reason] = stats.get(reason, 0) + 1
    if pnl < 0:
        stats["losses"] = stats.get("losses", 0) + 1
    return sr.get("closed_at"), pnl, bought


async def _restore_universe_source(
    db: AsyncSession, existing_sid: str, sess: ORBSessionState
) -> None:
    """Universe attribution: a session whose universe was replaced by the full-universe
    RVOL selection stays attributed to it after a restart (heartbeat/EOD rewrites of
    session_stats keep the key because it is restored into sess.session_stats too)."""
    try:
        _src = await db.scalar(
            text("SELECT session_stats->>'universe_source' FROM orb_sessions WHERE id=:sid"),
            {"sid": existing_sid},
        )
    except Exception as exc:  # noqa: BLE001 — optional attribution key; restart must not fail on it
        logger.debug("restore_universe_source_failed err=%s", exc)
        _src = None
    if isinstance(_src, str) and _src in ("premarket", "full_universe_rvol"):
        sess.universe_source = _src
        if _src != "premarket":
            sess.session_stats["universe_source"] = _src


async def _read_session_stats_json(
    db: AsyncSession, existing_sid: str, sql: str, fail_event: str
) -> tuple[Any, Any]:
    """Read one JSON key of orb_sessions.session_stats. Returns (raw, parsed).

    A failed read gives (None, None); an unparseable string gives (raw, None).
    """
    raw: Any = None
    try:
        raw = await db.scalar(text(sql), {"sid": existing_sid})
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as exc:  # noqa: BLE001 — best-effort restore of an optional key (fail-open)
        logger.debug(fail_event + " err=%s", exc)
        parsed = None
    return raw, parsed


def _str_lists(d: dict[Any, Any]) -> dict[str, list[str]]:
    return {str(k): [str(r) for r in v] if isinstance(v, list) else [] for k, v in d.items()}


async def _restore_eligibility(db: AsyncSession, existing_sid: str, sess: ORBSessionState) -> None:
    """Eligibility exclusions: keep them in force (entry gate) and in session_stats
    (heartbeat/EOD rewrite the whole object) after a restart. alt-agi input: fail-open."""
    _, _elig = await _read_session_stats_json(
        db, existing_sid,
        "SELECT session_stats->'eligibility' FROM orb_sessions WHERE id=:sid",
        "restore_eligibility_failed",
    )
    if not isinstance(_elig, dict):
        return
    sess.session_stats["eligibility"] = _elig
    _excl = _elig.get("excluded")
    if isinstance(_excl, dict) and settings.ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS and (
        LEVER_ELIGIBILITY_EXCLUSION not in sess.agi_levers_disabled
    ):
        sess.eligibility_excluded.update(_str_lists(_excl))


async def _restore_catalyst_veto(
    db: AsyncSession, existing_sid: str, sess: ORBSessionState
) -> None:
    """catalyst_veto lever: vetoes are sticky for the session; keep them after F9."""
    _, _cv = await _read_session_stats_json(
        db, existing_sid,
        "SELECT session_stats->'catalyst_veto' FROM orb_sessions WHERE id=:sid",
        "restore_catalyst_veto_failed",
    )
    if not isinstance(_cv, dict):
        return
    sess.session_stats["catalyst_veto"] = _cv
    _vet = _cv.get("vetoed")
    if isinstance(_vet, dict) and LEVER_CATALYST_VETO not in sess.agi_levers_disabled:
        sess.catalyst_vetoed.update(_str_lists(_vet))


async def _restore_regime_playbook(
    db: AsyncSession, existing_sid: str, sess: ORBSessionState
) -> None:
    """Regime playbook: keep the session's playbook across F9 (re-deriving it from a
    fresh SPY/VIX fetch could switch rules mid-session for open positions).

    A stored playbook dict re-applies its values; an explicit null (or an unparseable
    string) resets to BASE_RULES; an absent / malformed key leaves sess.rules untouched.
    """
    _pb_raw, _pb = await _read_session_stats_json(
        db, existing_sid,
        "SELECT session_stats->'regime_playbook' FROM orb_sessions WHERE id=:sid",
        "restore_regime_playbook_failed",
    )
    if isinstance(_pb, dict) and isinstance(_pb.get("values"), dict):
        sess.rules, _applied = alt_orb.session_rules(_pb["values"])
        sess.session_stats["regime_playbook"] = (
            {"condition": _pb.get("condition"), "values": _applied} if _applied else None)
        logger.info("regime_playbook_restored condition=%s values=%s",
                    _pb.get("condition"), _applied or "-")
    elif _pb_raw is not None and _pb is None:
        # the session ran with NO playbook (explicit null): keep the base rules even
        # if today's regime check now says a condition holds
        sess.rules = alt_orb.BASE_RULES
        sess.session_stats["regime_playbook"] = None
        logger.info("regime_playbook_restored condition=- (session started without one)")


async def _restore_snap_id_and_intel(
    existing_sid: str, session: ORBSessionState | None = None
) -> None:
    """Recompute vwap_or analytics and restore canonical snapshot identity + intel tiers."""
    sess = session if session is not None else _sess()
    for _c in sess.candidates:
        if all(_c.get(_k) for _k in ("or_high", "or_low", "or_close")):
            try:
                _c["vwap_or"] = alt_orb.compute_vwap_or(_c["or_high"], _c["or_low"], _c["or_close"])
            except (ValueError, TypeError, ArithmeticError) as exc:
                logger.debug("vwap_or_calc_failed symbol=%s err=%s", _c.get("symbol"), exc)

    if sess.candidates and existing_sid:
        async with _sessions() as _snap_db:
            _frozen_at_committed = await _snap_db.scalar(
                text("SELECT frozen_at FROM orb_sessions WHERE id=:sid"), {"sid": existing_sid}
            )
        if _frozen_at_committed:
            sess.cand_snap_id = candidate_snap_id(
                existing_sid, _frozen_at_committed, alt_orb.config()["digest"]
            )
            sess.cand_digest = candidate_content_digest(
                sess.candidates, existing_sid, alt_orb.config()["digest"]
            )
            await _fetch_intel_tiers_at_freeze(
                sess.candidates, sess.cand_snap_id or "", session=sess
            )


async def _session_restore_branch(
    session_date: date,
    executor: Executor,
    session_close: datetime,
    existing_sid: str,
    session: ORBSessionState | None = None,
) -> tuple[datetime, asyncio.Task[None] | None]:
    """Restore a frozen session from DB (F9 restart path). Returns (finalized_at, stream_task)."""
    sess = session if session is not None else _sess()
    sess.session_id = existing_sid
    logger.info("session_restored session_id=%s — skipping OR collection", existing_sid[:16])

    await _restore_session_state_from_db(existing_sid, session=sess)
    logger.info(
        "session_restored candidates=%d active_positions=%d session_entries=%d",
        len(sess.candidates),
        len(sess.active_positions),
        len(sess.session_entries),
    )

    await _restore_snap_id_and_intel(existing_sid, session=sess)

    # Restore sector rotation filter state so the restart session uses the same
    # filter as a fresh session. Without this, all sectors pass (fail-open) after
    # restart, bypassing the sector filter for the rest of the session.
    try:
        from app.orb_universe import fetch_sector_sma_state
        sess.sector_sma_state = await fetch_sector_sma_state(executor, session_date)
        logger.info(
            "sector_rotation_restored sectors_above_sma=%d/%d",
            sum(1 for v in sess.sector_sma_state.values() if v),
            len(sess.sector_sma_state),
        )
    except Exception as exc:  # noqa: BLE001 — optional filter, fail-open (logged)
        logger.warning("sector_rotation_restore_failed err=%s — filter disabled for session", exc)
        sess.sector_sma_state = {}

    # F6-restart: build BreakoutCallback replacing the former _on_breakout closure.
    # finalized_at starts at now (session already finalized before restart).
    _brk_ctx = BreakoutCallback(session=sess, executor=executor, session_close=session_close)
    _brk_ctx.set_finalized(datetime.now(UTC))
    finalized_at = _brk_ctx.finalized_at  # for _confirm_and_enter compatibility

    # Resume the post-freeze eligibility re-check (a fresh session starts it after OR
    # collection; without this a restarted worker never picks up newer records).
    from app.orb_session import (  # noqa: PLC0415 (avoid cycle)
        start_catalyst_veto_poll,
        start_eligibility_recheck,
    )

    start_eligibility_recheck(session_date, session=sess)
    # ...and the catalyst-veto poll: without it a restart silently stops new vetoes
    # (existing ones are restored from session_stats above).
    start_catalyst_veto_poll(session=sess)

    # Recreate IEX stream from persisted candidate list
    stream = None
    stream_task = None
    restored_symbols = [c["symbol"] for c in sess.candidates if c.get("symbol")][:30]
    if restored_symbols:
        try:
            from app.brokers.orb_stream import ORBStream
            from app.brokers.orb_stream import OROpeningRange as _OR

            stream = ORBStream(
                symbols=restored_symbols,
                api_key=settings.ALPACA_KEY_ID,
                api_secret=settings.ALPACA_SECRET_KEY,
                on_breakout=lambda evt: asyncio.ensure_future(on_breakout_handler(evt, _brk_ctx)),
                on_status=lambda s, c: on_trading_status(s, c, sess, executor),
            )
            # Seed finalized OR data so crossing detector is armed
            for c in sess.candidates:
                if c.get("or_high"):
                    snap = _OR(
                        symbol=c["symbol"],
                        or_open=c["or_open"],
                        or_high=c["or_high"],
                        or_low=c["or_low"],
                        or_close=c["or_close"],
                        or_volume=int(c.get("or_volume", 0) or 0),
                        observed_at=datetime.now(UTC),
                        is_bullish=bool(c.get("is_bullish")),
                        trade_count=0,
                    )
                    stream.finalize_opening_range(c["symbol"], snap)
            # Stream task is created AFTER reconcile (see below) to prevent concurrent fill
            # dispatch during the reconcile DB round-trips (H8 fix).
            logger.info("restart_stream_configured symbols=%d", len(restored_symbols))
        except Exception as exc:  # reconcile must still run; logged with traceback
            logger.warning("restart_stream_failed err=%s — no live breakout detection", exc,
                           exc_info=True)
            stream = None

    # Reconcile broker state before resuming (ensures stops are placed).
    # Stream must NOT be started yet — a fill arriving during reconcile could dispatch
    # handle_fill concurrently with the reconcile's own handle_fill call for the same order.
    await _reconcile_broker_state(executor, existing_sid, session=sess)

    if stream is not None:
        stream_task = asyncio.create_task(stream.run(), name="orb-iex-stream")
        logger.info("restart_stream_started symbols=%d", len(restored_symbols))

    return finalized_at or datetime.now(UTC), stream_task  # always set via _brk_ctx
