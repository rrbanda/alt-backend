"""Premarket event-risk recording: alt-agi eligibility + event calendar.

Reads alt-agi's two premarket PUBLIC_OBSERVATION records at the universe freeze
(~09:25 ET) and the candidate freeze (09:35:30 ET) and records them next to the
decision attribution. This module only OBSERVES: nothing it returns is read by a
trading path, so it never changes the universe, candidates, quantities or orders.

  GET /v1/market-data/eligibility?session_date=     → per-symbol eligible / reasons /
      halt_status / liquidity_tier / split_within_2_sessions (+ record status)
  GET /v1/market-data/event-calendar?session_date=  → high_importance_in_session,
      high_importance_premarket, is_early_close, market_events[], earnings[]

Eligibility hard exclusions (HALTED / SPLIT_WITHIN_2_SESSIONS / ILLIQUID) are a safety
rule enforced separately by app/orb_session.py (ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS,
default on). Here, an ineligible symbol whose reasons hit an enforced hard reason is
logged INFO ``eligibility excluded (enforced)``; any other ineligible symbol (flag off,
or a non-hard reason such as PRICE_BELOW_MIN) is logged WARNING ``eligibility
would-block (log-only)`` so shadow divergence is countable. Event-calendar flags are
always log-only.

Only the published record is used (``published: true``); ``live=true`` is never
requested and an unpublished (computed-on-demand) response is logged as NOT_PUBLISHED.

Fail open: every fetch runs in a background task with a short timeout; disabled /
unconfigured / error / timeout / malformed / stale → status logged ("unavailable").
No function here raises.

Where it is recorded:
  * sess.session_stats["event_risk"] (merged into orb_sessions.session_stats JSONB —
    no schema change; orb_decision_attribution has no extensible column);
  * structured logs: ``event_risk_logged`` (session level), the per-symbol
    enforced / would-block lines above, and ``attribution_event_risk`` (per traded
    symbol, at attribution time).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date
from typing import Any

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.intents import ORBSessionState
from app.orb_utilities import LEVER_ELIGIBILITY_EXCLUSION
from app.services.intelligence_consumer import (
    KNOWN_ELIGIBILITY_BLOCKING_REASONS,
    parse_hard_reasons,
)

logger = logging.getLogger(__name__)

# Both fetches run concurrently in a background task; neither may hold anything up.
EVENT_RISK_FETCH_TIMEOUT_SECONDS = 5.0
_PERSIST_TIMEOUT_SECONDS = 3.0
_MAX_MARKET_EVENTS = 30
_MAX_EARNINGS = 100

NOT_ASSESSED = "NOT_ASSESSED"


def _enforced_reasons(sess: ORBSessionState | None = None) -> frozenset[str]:
    """Hard reasons the worker enforces (empty when ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS is
    off or the eligibility_exclusion AI lever is disabled for the session).

    Mirrors orb_session.eligibility_exclusions_enabled / eligibility_hard_reasons (not
    imported: orb_session imports this module).
    """
    if not bool(getattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS", True)):
        return frozenset()
    if sess is not None and LEVER_ELIGIBILITY_EXCLUSION in sess.agi_levers_disabled:
        return frozenset()
    return parse_hard_reasons(getattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_HARD_REASONS", None))


def _sess() -> ORBSessionState:
    from app.orb_worker import _sess as _worker_sess  # noqa: PLC0415

    return _worker_sess()


def _published_payload(
    resp: object, key: str, session_date: str
) -> tuple[str, dict[str, Any] | None, dict[str, Any]]:
    """(status, typed_output, meta) from a /v1/market-data/* response. Pure, lenient."""
    if not isinstance(resp, dict):
        return "MALFORMED", None, {}
    meta = {
        "intelligence_id": resp.get("intelligence_id"),
        "record_status": resp.get("status"),
        "as_of": resp.get("as_of"),
    }
    if resp.get("published") is not True:
        return "NOT_PUBLISHED", None, meta
    typed = resp.get(key)
    if isinstance(typed, str):
        try:
            typed = json.loads(typed)
        except ValueError:
            return "MALFORMED", None, meta
    if not isinstance(typed, dict):
        return "MALFORMED", None, meta
    rec_date = resp.get("session_date") or typed.get("session_date")
    if rec_date != session_date:
        meta["record_session_date"] = rec_date
        return "STALE", None, meta
    return "OK", typed, meta


def summarize_eligibility(resp: object, session_date: str) -> dict[str, Any]:
    """Session-level eligibility summary with a per-symbol map. Pure, never raises."""
    status, typed, meta = _published_payload(resp, "eligibility", session_date)
    out: dict[str, Any] = {"status": status, **meta}
    if typed is None:
        return out
    symbols: dict[str, dict[str, Any]] = {}
    rows = typed.get("symbols")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
            continue
        reasons = row.get("reasons")
        reasons = [str(r) for r in reasons] if isinstance(reasons, list) else []
        eligible = row.get("eligible")
        symbols[row["symbol"].strip().upper()] = {
            "eligible": eligible if isinstance(eligible, bool) else None,
            "reasons": reasons,
            "blocking_reasons": [r for r in reasons if r in KNOWN_ELIGIBILITY_BLOCKING_REASONS],
            "halt_status": row.get("halt_status"),
            "liquidity_tier": row.get("liquidity_tier"),
            "split_within_2_sessions": row.get("split_within_2_sessions"),
        }
    out["symbols"] = symbols
    if meta.get("record_status") == "INSUFFICIENT_DATA":
        out["note"] = "INSUFFICIENT_DATA: halts feed unavailable upstream; halt_status UNKNOWN"
    return out


def summarize_event_calendar(resp: object, session_date: str) -> dict[str, Any]:
    """Session-level event flags + compact event / earnings lists. Pure, never raises."""
    status, typed, meta = _published_payload(resp, "event_calendar", session_date)
    out: dict[str, Any] = {"status": status, **meta}
    if typed is None:
        return out
    for flag in ("high_importance_in_session", "high_importance_premarket", "is_early_close"):
        out[flag] = typed.get(flag)
    out["session_close_et"] = typed.get("session_close_et")
    events = typed.get("market_events")
    out["market_events"] = [
        {k: e.get(k) for k in ("event_type", "time_et", "importance", "during_regular_session")}
        for e in (events if isinstance(events, list) else [])[:_MAX_MARKET_EVENTS]
        if isinstance(e, dict)
    ]
    earnings = typed.get("earnings")
    out["earnings"] = [
        {k: e.get(k) for k in ("symbol", "timing", "affects_session_open")}
        for e in (earnings if isinstance(earnings, list) else [])[:_MAX_EARNINGS]
        if isinstance(e, dict)
    ]
    return out


def symbol_event_risk(snapshot: dict[str, Any] | None, symbol: str) -> dict[str, Any]:
    """Per-symbol view: eligibility entry (or NOT_ASSESSED / unavailable) + session flags."""
    snap = snapshot if isinstance(snapshot, dict) else {}
    elig_raw = snap.get("eligibility")
    cal_raw = snap.get("event_calendar")
    elig: dict[str, Any] = elig_raw if isinstance(elig_raw, dict) else {}
    cal: dict[str, Any] = cal_raw if isinstance(cal_raw, dict) else {}
    sym = symbol.upper()
    if elig.get("status") == "OK":
        entry = (elig.get("symbols") or {}).get(sym) or {"status": NOT_ASSESSED}
    else:
        entry = {"status": f"unavailable:{elig.get('status', 'NOT_FETCHED')}"}
    earn = [e for e in cal.get("earnings") or [] if str(e.get("symbol", "")).upper() == sym]
    return {
        "symbol": sym,
        "eligibility": entry,
        "eligibility_record_status": elig.get("record_status"),
        "event_calendar_status": cal.get("status", "NOT_FETCHED"),
        "high_importance_in_session": cal.get("high_importance_in_session"),
        "high_importance_premarket": cal.get("high_importance_premarket"),
        "is_early_close": cal.get("is_early_close"),
        "earnings_affects_session_open": any(e.get("affects_session_open") is True for e in earn),
    }


async def _fetch(consumer: Any, kind: str, session_date: str) -> object:
    fetch = getattr(consumer, "fetch_market_data_record", None)
    if consumer is None or fetch is None or not getattr(consumer, "api_configured", False):
        return _Unavailable("NOT_CONFIGURED")
    try:
        return await asyncio.wait_for(
            fetch(kind, session_date), timeout=EVENT_RISK_FETCH_TIMEOUT_SECONDS
        )
    except TimeoutError:
        return _Unavailable("TIMEOUT")
    except Exception as exc:  # noqa: BLE001 — observe-only input; failure recorded as UNAVAILABLE
        return _Unavailable(f"UNAVAILABLE: {exc!r}"[:200])


class _Unavailable:
    def __init__(self, reason: str) -> None:
        self.reason = reason


def _summarize(resp: object, fn: Any, session_date: str) -> dict[str, Any]:
    if isinstance(resp, _Unavailable):
        status = "NOT_CONFIGURED" if resp.reason == "NOT_CONFIGURED" else (
            "TIMEOUT" if resp.reason == "TIMEOUT" else "UNAVAILABLE")
        return {"status": status, "detail": resp.reason}
    out = fn(resp, session_date)
    return out if isinstance(out, dict) else {"status": "MALFORMED"}


async def _log_event_risk_bg(
    session_date: date, stage: str, symbols: list[str], sess: ORBSessionState
) -> None:
    """Background wrapper: background_tasks holds Task[None]; the snapshot is discarded."""
    await log_event_risk(session_date, stage, symbols, session=sess)


async def log_event_risk(
    session_date: date,
    stage: str,
    symbols: list[str],
    session: ORBSessionState | None = None,
) -> dict[str, Any]:
    """Fetch, summarize, log and persist the event-risk snapshot. Observe-only; never raises.

    Returns the snapshot (for tests); callers on trading paths must ignore it.
    """
    try:
        sess = session if session is not None else _sess()
        sd = session_date.isoformat()
        consumer = sess.intel_consumer
        elig_resp, cal_resp = await asyncio.gather(
            _fetch(consumer, "eligibility", sd), _fetch(consumer, "event-calendar", sd)
        )
        elig = _summarize(elig_resp, summarize_eligibility, sd)
        cal = _summarize(cal_resp, summarize_event_calendar, sd)
        syms = sorted({str(s).upper() for s in symbols if s})
        snapshot: dict[str, Any] = {
            "event_calendar_mode": "LOG_ONLY",
            "stage": stage,
            "session_date": sd,
            "eligibility": elig,
            "event_calendar": cal,
        }
        per_symbol = {s: symbol_event_risk(snapshot, s)["eligibility"] for s in syms}
        snapshot["symbols"] = per_symbol
        enforced_reasons = _enforced_reasons(sess)
        ineligible = sorted(s for s, e in per_symbol.items() if e.get("eligible") is False)
        enforced = [s for s in ineligible
                    if set(per_symbol[s].get("reasons") or []) & enforced_reasons]
        would_block = [s for s in ineligible if s not in enforced]
        snapshot["eligibility_enforcement"] = "ENFORCED" if enforced_reasons else "LOG_ONLY"
        snapshot["enforced_reasons"] = sorted(enforced_reasons)
        snapshot["enforced"] = enforced
        snapshot["would_block"] = would_block
        stages = sess.session_stats.setdefault("event_risk", {})
        stages[stage] = snapshot
        stages["latest"] = stage

        for sym in ineligible:
            entry = per_symbol[sym]
            is_enforced = sym in enforced
            logger.log(
                logging.INFO if is_enforced else logging.WARNING,
                "%s symbol=%s blocking_reasons=%s reasons=%s "
                "halt_status=%s liquidity_tier=%s stage=%s intelligence_id=%s record_status=%s",
                "eligibility excluded (enforced)" if is_enforced
                else "eligibility would-block (log-only)",
                sym, ",".join(entry.get("blocking_reasons") or []),
                ",".join(entry.get("reasons") or []), entry.get("halt_status"),
                entry.get("liquidity_tier"), stage, elig.get("intelligence_id"),
                elig.get("record_status"),
            )
        if elig.get("status") != "OK" or cal.get("status") != "OK":
            logger.info(
                "event_risk_unavailable stage=%s eligibility=%s event_calendar=%s — "
                "recording only, trading unaffected", stage, elig.get("status"), cal.get("status"),
            )
        logger.info(
            "event_risk_logged stage=%s eligibility=%s record_status=%s assessed=%d "
            "not_assessed=%d enforced=%d would_block=%d event_calendar=%s "
            "high_importance_in_session=%s "
            "high_importance_premarket=%s is_early_close=%s",
            stage, elig.get("status"), elig.get("record_status"),
            sum(1 for e in per_symbol.values() if "eligible" in e),
            sum(1 for e in per_symbol.values() if e.get("status") == NOT_ASSESSED),
            len(enforced), len(would_block), cal.get("status"),
            cal.get("high_importance_in_session"),
            cal.get("high_importance_premarket"), cal.get("is_early_close"),
        )
        await _persist(sess)
        return snapshot
    except Exception as exc:  # noqa: BLE001 — observe-only recording must never surface
        logger.warning("event_risk_log_failed stage=%s err=%r — ignored", stage, exc)
        return {}


async def _persist(sess: ORBSessionState) -> None:
    """Merge session_stats["event_risk"] into orb_sessions.session_stats. Bounded, non-fatal."""
    payload = sess.session_stats.get("event_risk")
    if not sess.session_id or not payload:
        return
    from sqlalchemy import text  # noqa: PLC0415

    async def _write() -> None:
        async with _sessions.begin() as db:
            await db.execute(
                text("""
                    UPDATE orb_sessions
                    SET session_stats = COALESCE(session_stats, '{}'::jsonb)
                                        || jsonb_build_object('event_risk', CAST(:e AS jsonb))
                    WHERE id = :sid
                """),
                {"sid": sess.session_id, "e": json.dumps(payload, default=str)},
            )

    try:
        await asyncio.wait_for(_write(), timeout=_PERSIST_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 — observe-only persist (incl. TimeoutError)
        logger.warning("event_risk_persist_failed err=%r — continuing", exc)


def start_event_risk_log(
    session_date: date,
    stage: str,
    symbols: list[str],
    session: ORBSessionState | None = None,
) -> asyncio.Task[None] | None:
    """Fire-and-forget log_event_risk in sess.background_tasks. Never raises."""
    try:
        sess = session if session is not None else _sess()
        task = asyncio.create_task(
            _log_event_risk_bg(session_date, stage, list(symbols), sess),
            name=f"orb-event-risk-{stage}",
        )
        sess.background_tasks.add(task)
        task.add_done_callback(sess.background_tasks.discard)
        return task
    except Exception as exc:  # noqa: BLE001 — observe-only; never blocks the session
        logger.warning("event_risk_log_start_failed stage=%s err=%r — ignored", stage, exc)
        return None


def log_attribution_event_risk(sess: ORBSessionState, symbol: str, signal_id: str | None) -> None:
    """Structured per-symbol line emitted with the decision attribution. Never raises."""
    try:
        stages = sess.session_stats.get("event_risk") or {}
        snap = stages.get(stages.get("latest")) if isinstance(stages, dict) else None
        view = symbol_event_risk(snap, symbol)
        e = view["eligibility"]
        logger.info(
            "attribution_event_risk symbol=%s signal=%s stage=%s eligible=%s blocking_reasons=%s "
            "halt_status=%s liquidity_tier=%s split_within_2_sessions=%s eligibility_status=%s "
            "record_status=%s high_importance_in_session=%s high_importance_premarket=%s "
            "is_early_close=%s earnings_affects_session_open=%s event_calendar=%s "
            "event_calendar_mode=LOG_ONLY",
            view["symbol"], signal_id, (snap or {}).get("stage"), e.get("eligible"),
            ",".join(e.get("blocking_reasons") or []), e.get("halt_status"),
            e.get("liquidity_tier"), e.get("split_within_2_sessions"), e.get("status", "OK"),
            view["eligibility_record_status"], view["high_importance_in_session"],
            view["high_importance_premarket"], view["is_early_close"],
            view["earnings_affects_session_open"], view["event_calendar_status"],
        )
    except Exception as exc:  # noqa: BLE001 — observe-only attribution log line
        logger.debug("attribution_event_risk_failed symbol=%s err=%r", symbol, exc)
