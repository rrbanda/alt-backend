"""ORB session lifecycle — session persistence, universe orchestration, and OR collection branch.

Owns everything that happens between 'universe is built' and 'entry window opens':
  - Persisting the session and universe to DB (persist_session, _persist_session_and_scan)
  - Building the fresh universe from scan or ADV (_build_fresh_universe)
  - Collecting opening ranges and finalizing candidates (_session_or_collection_branch)
  - SPY regime context (_check_spy_regime)

orb_worker.run_session() delegates all of this here, keeping the orchestrator thin.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import BreakoutCallback, ORBSessionState
from app.metrics import orb_candidates
from app.orb_event_risk_log import start_event_risk_log
from app.orb_full_universe import (
    PREP_LATEST_START_ET,
    full_universe_enabled,
    prep_start_too_late,
    prepare_full_universe,
    select_full_universe,
)
from app.orb_or_collection import (
    _collect_or_rest_batch,
    _fetch_intel_tiers_at_freeze,
    _finalize_or_from_stream,
    finalize_candidates,
)
from app.orb_risk import on_trading_status
from app.orb_scan import _add_etf_floor_to_universe, build_universe_from_premarket_scan
from app.orb_universe import (
    STREAM_SYMBOL_CAP,
    _fetch_premarket_scan_symbols,
    attach_iex_volume_share,
    build_universe,
    fetch_daily_bars,
    fetch_or_baseline,
    fetch_sector_sma_state,
)
from app.orb_utilities import LEVER_CATALYST_VETO, LEVER_ELIGIBILITY_EXCLUSION, _et, _wait_until
from app.research import alt_orb
from app.services.intelligence_consumer import (
    EligibilityFetch,
    eligibility_exclusions,
    parse_hard_reasons,
)
from app.services.orb_snapshot import candidate_content_digest, candidate_snap_id

logger = logging.getLogger(__name__)


def _sess() -> ORBSessionState:
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


async def _check_spy_regime(
    executor: Executor, session_date: date, session: ORBSessionState | None = None
) -> None:
    """Fetch SPY prior close and log the 200-day SMA context for observability.

    Day traders care about today's price action, not a 200-day lagging average.
    The SMA200 is a swing-trader tool — blocking an ORB trade on a stock with
    500% RVOL on FDA approval because SPY is 1% below its SMA200 is wrong.
    The RVOL >= 1.5 filter and catalyst filters already handle directionless days.

    This function:
      - Sets sess.spy_prior_close for the relative-strength-vs-SPY check
      - Logs the SMA200 position for analytics and observability
      - Never blocks entries (always returns None); the flag it sets feeds the
        market-regime sizing rule (orb_sizing), which halves size below SMA200
    """
    sess = session if session is not None else _sess()
    try:
        bars = await fetch_daily_bars(executor, ["SPY"], session_date, 310)
        spy_bars = bars.get("SPY", [])
        if len(spy_bars) < 2:
            logger.warning("spy_context: insufficient bars=%d — skipping", len(spy_bars))
            return
        closes = [float(b["c"]) for b in spy_bars]
        last_close = closes[-1]
        sess.spy_prior_close = Decimal(str(last_close))
        if len(closes) >= 200:
            sma200 = sum(closes[-200:]) / 200
            sess.spy_below_sma200 = last_close < sma200
            context = "below_sma200" if sess.spy_below_sma200 else "above_sma200"
            logger.info(
                "spy_context: prior_close=%.2f sma200=%.2f position=%s"
                " — bear regime reduces position size by 50%%",
                last_close,
                sma200,
                context,
            )
        else:
            logger.info("spy_context: prior_close=%.2f (< 200 bars for SMA)", last_close)
    except Exception as exc:  # noqa: BLE001 — market-data context, fail-open
        logger.debug("spy_context fetch failed err=%s — spy_prior_close not set", exc)

    # VIX regime: stress (VIX > 30) → half position size.
    # VIX > 30 means implied 30-day vol > 30% annualized — false breakout rate is elevated
    # and stop distances underestimate actual moves. Alpaca doesn't serve ^VIX directly;
    # VIXY (ProShares VIX Short-Term Futures ETF) tracks VIX futures. Its price is NOT
    # the VIX level — it's an ETF price (~$20-80). We use VIXY's implied vol proxy:
    # VIXY daily % move > 5% signals a VIX spike day (correlated with VIX > 30).
    _VIXY_SPIKE_THRESHOLD_PCT = 5.0
    try:
        vix_bars = await fetch_daily_bars(executor, ["VIXY"], session_date, 5)
        vix_data = vix_bars.get("VIXY", [])
        if len(vix_data) >= 2:
            prev_close = float(vix_data[-2]["c"])
            last_close = float(vix_data[-1]["c"])
            if prev_close > 0:
                # signed: only a volatility SPIKE (VIXY up > 5 %) is stress; a falling
                # VIXY means volatility is easing and must not halve position sizes
                vixy_move_pct = (last_close - prev_close) / prev_close * 100
                sess.vix_stress = vixy_move_pct > _VIXY_SPIKE_THRESHOLD_PCT
                logger.info(
                    "vix_context: VIXY prev=%.2f last=%.2f move=%.2f%% stress=%s threshold=%.1f%%",
                    prev_close, last_close, vixy_move_pct, sess.vix_stress,
                    _VIXY_SPIKE_THRESHOLD_PCT,
                )
    except Exception as exc:  # noqa: BLE001 — market-data context, fail-open
        logger.debug("vix_context fetch failed err=%s — vix_stress stays False (fail-open)", exc)


def _session_id_from(session_date: date, scope: str, version: str, config_digest: str) -> str:
    raw = json.dumps([str(session_date), scope, version, config_digest], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _universe_source(item: dict[str, Any]) -> str:
    """etf_floor > full_universe_rvol > scan > adv_fallback."""
    if item.get("is_etf_floor"):
        return "etf_floor"
    if item.get("from_full_universe"):
        return "full_universe_rvol"
    if item.get("from_scan"):
        return "scan"
    return "adv_fallback"


async def _insert_universe_rows(
    db: AsyncSession, sid: str, universe: list[dict[str, Any]], upsert: bool = False
) -> None:
    """Write orb_universe rows.

    upsert=False (premarket build): first write wins (ON CONFLICT DO NOTHING) so a
    restart re-running the build cannot rewrite the frozen universe.
    upsert=True (final full-universe selection): the final selection's attribution —
    source, ATR, ADV, prior close and rank — replaces an overlapping premarket row, so
    restore and the export see the values that were actually traded on.
    """
    conflict = (
        """ON CONFLICT (session_id, symbol) DO UPDATE SET
                    asset_id=EXCLUDED.asset_id, atr14=EXCLUDED.atr14, adv20=EXCLUDED.adv20,
                    prior_close=EXCLUDED.prior_close, rank=EXCLUDED.rank,
                    source=EXCLUDED.source"""
        if upsert
        else "ON CONFLICT (session_id, symbol) DO NOTHING"
    )
    for item in universe:
        await db.execute(
            text(f"""
                INSERT INTO orb_universe
                    (session_id, symbol, asset_id, atr14, adv20, prior_close, rank, source)
                VALUES (:sid, :symbol, :asset_id, :atr14, :adv20, :prior_close, :rank, :source)
                {conflict}
            """),
            dict(
                sid=sid,
                symbol=item["symbol"],
                asset_id=item["asset_id"],
                atr14=str(item["atr14"]),
                adv20=str(item["adv20"]),
                prior_close=str(item["prior_close"]),
                rank=item.get("rank", 0),  # ETF floor items have no rank key
                source=_universe_source(item),
            ),
        )


async def _persist_universe_source(db: AsyncSession, sid: str, source: str) -> None:
    """Record the session's universe source in orb_sessions.session_stats (JSONB).

    Merged into the existing object so it survives alongside the counters; the
    in-memory sess.session_stats carries the same key so heartbeat/EOD rewrites keep it.
    """
    await db.execute(
        text("""
            UPDATE orb_sessions
            SET session_stats = COALESCE(session_stats, '{}'::jsonb)
                                || jsonb_build_object('universe_source', CAST(:src AS text))
            WHERE id = :sid
        """),
        {"sid": sid, "src": source},
    )


async def persist_session(
    db: AsyncSession,
    session_date: date,
    universe: list[dict[str, Any]],
    feed: str,
) -> str:
    """Write orb_sessions and orb_universe rows; return session_id.
    F2: caller owns the transaction — do NOT call db.commit() here.
    """
    cfg = alt_orb.config()
    config_digest = cfg["digest"]
    version = f"{alt_orb.ID}.{alt_orb.VERSION}"
    scope = settings.gate_scope
    sid = _session_id_from(session_date, scope, version, config_digest)

    await db.execute(
        text("""
            INSERT INTO orb_sessions
                (id, session, strategy_version, config_digest, feed, scope, universe_count)
            VALUES (:id, :session, :version, :digest, :feed, :scope, :ucount)
            ON CONFLICT (id) DO NOTHING
        """),
        dict(
            id=sid,
            session=session_date,
            version=version,
            digest=config_digest,
            feed=feed,
            scope=scope,
            ucount=len(universe),
        ),
    )
    await _insert_universe_rows(db, sid, universe)
    # F2: no db.commit() — caller's begin() will commit on successful exit
    logger.info("session_persisted id=%s session=%s", sid[:16], session_date)
    try:
        import structlog as _sl

        _sl.contextvars.bind_contextvars(session_id=sid[:16])
    except Exception as exc:  # noqa: BLE001 — log context is cosmetic
        logger.debug("structlog_bind_failed err=%s", exc)
    return sid


async def _persist_session_and_scan(
    session_date: date,
    universe: list[dict[str, Any]],
    scan_candidates: list[dict[str, Any]],
    session: ORBSessionState | None = None,
) -> None:
    """Persist the new session row and pre-market scan candidates to DB.

    Writes orb_sessions (via persist_session) and orb_premarket_scans.
    Updates sess.session_id. Non-fatal on scan persist failure — trading
    continues with a missing scan record (dashboard gap only, not execution gap).
    """
    sess = session if session is not None else _sess()
    async with _sessions.begin() as db:
        sess.session_id = await persist_session(
            db, session_date, universe, sess.resolved_feed
        )

    if scan_candidates and sess.session_id:
        try:
            scan_id = hashlib.sha256(f"premarket-scan:{sess.session_id}".encode()).hexdigest()[
                :32
            ]
            async with _sessions.begin() as db:
                await db.execute(
                    text("""
                        INSERT INTO orb_premarket_scans
                            (id, session_id, source, scanned_at, total_returned, candidates)
                        VALUES (:id, :sid, 'tradingview', now(), :total, :cands)
                        ON CONFLICT (id) DO NOTHING
                    """),
                    {
                        "id": scan_id,
                        "sid": sess.session_id,
                        "total": len(scan_candidates),
                        "cands": json.dumps(scan_candidates),
                    },
                )
            logger.info(
                "premarket_scan_persisted session_id=%s total=%d",
                sess.session_id[:16],
                len(scan_candidates),
            )
        except Exception as exc:  # noqa: BLE001 — dashboard record only; never blocks trading
            logger.warning("premarket_scan_persist_failed err=%s", exc)


_ADV_TOP_UP_TIMEOUT_SECONDS = 60.0


async def _top_up_thin_universe(
    universe: list[dict[str, Any]], session_date: date, executor: Any, feed: str,
    adv_cache: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Add ADV top-30 names (not already present) until the universe holds at least
    ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE stocks. Fails open: on any error or timeout the
    universe is returned unchanged. ``adv_cache`` (already-built ADV list) avoids a
    second fetch."""
    target = int(getattr(settings, "ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE", 20) or 0)
    stocks = [u for u in universe if not u.get("is_etf_floor")]
    if target <= 0 or len(stocks) >= target:
        return universe
    adv = list(adv_cache or [])
    if not adv:
        try:
            adv = await asyncio.wait_for(build_universe(session_date, executor, feed=feed),
                                         timeout=_ADV_TOP_UP_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 — includes TimeoutError; fail open
            logger.warning("universe_top_up_failed err=%r — keeping %d stocks", exc, len(stocks))
            return universe
        if adv_cache is not None:
            adv_cache.extend(adv)
    have = {str(u.get("symbol")) for u in universe}
    added: list[dict[str, Any]] = []
    for item in adv:
        if len(stocks) + len(added) >= target:
            break
        sym = str(item.get("symbol") or "")
        if sym and sym not in have:
            added.append(item)
            have.add(sym)
    if added:
        logger.info("universe_topped_up stocks=%d added=%d target=%d added_symbols=%s",
                    len(stocks), len(added), target, ",".join(str(a["symbol"]) for a in added))
    return universe + added


def _fit_stream_cap(universe: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep every symbol on the 30-slot IEX stream: ETF floor first, then stocks by rank.

    Only streamed symbols can fire breakouts, so the universe is never larger than the
    stream. ETF floor entries are appended last by _add_etf_floor_to_universe and were
    previously the ones cut by a plain [:30] slice.
    """
    etfs = [u for u in universe if u.get("is_etf_floor")]
    stocks = [u for u in universe if not u.get("is_etf_floor")]
    kept = etfs + stocks[: max(0, STREAM_SYMBOL_CAP - len(etfs))]
    if len(kept) < len(universe):
        logger.info(
            "universe_trimmed_to_stream_cap kept=%d dropped=%s",
            len(kept), [u["symbol"] for u in stocks[STREAM_SYMBOL_CAP - len(etfs):]],
        )
    return kept


# Bounded so stream setup, OR baseline and persistence still finish before 09:30.
_UNIVERSE_REBUILD_TIMEOUT_SECONDS = 60.0


def _universe_freeze_time() -> time:
    hh, mm = str(alt_orb.RULE_MANIFEST["universe_freeze_et"][0]).split(":")
    return time(int(hh), int(mm))


async def _refreeze_universe_from_latest_scan(
    session_date: date,
    executor: Executor,
    feed: str,
    provisional: list[dict[str, Any]],
    provisional_scan: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """At RULE_MANIFEST["universe_freeze_et"] (09:25 ET), rebuild from the latest scan.

    - Before 09:25: waits until 09:25, then re-fetches /v1/premarket-scan (alt-agi
      returns its latest non-superseded record) and rebuilds the scan universe.
    - At/after 09:25 (e.g. worker started late): the provisional build already used
      the latest scan — returned unchanged, no second fetch.
    - Fallback: scan unavailable, empty rebuild, error, or > 60 s → provisional
      universe (scan or ADV) is kept, so the session never starts without one.
    Returns (universe, scan_candidates) — scan_candidates is what gets persisted.
    """
    freeze_at = _et(session_date, _universe_freeze_time())
    if datetime.now(UTC) >= freeze_at:
        return provisional, provisional_scan
    await _wait_until(freeze_at)

    async def _rebuild() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        latest = await _fetch_premarket_scan_symbols(session_date.isoformat())
        if not latest:
            return [], []
        return (
            await build_universe_from_premarket_scan(latest, session_date, executor, feed=feed),
            latest,
        )

    _t0 = asyncio.get_running_loop().time()
    try:
        rebuilt, latest_scan = await asyncio.wait_for(
            _rebuild(), timeout=_UNIVERSE_REBUILD_TIMEOUT_SECONDS
        )
    except Exception as exc:  # noqa: BLE001 — includes TimeoutError; keep provisional universe
        logger.warning(
            "universe_freeze_rebuild_failed err=%r elapsed=%.1fs — keeping provisional universe (%d)",
            exc, asyncio.get_running_loop().time() - _t0, len(provisional),
        )
        return provisional, provisional_scan
    _elapsed = asyncio.get_running_loop().time() - _t0
    if not rebuilt:
        logger.warning(
            "universe_freeze_rebuild_empty — keeping provisional universe (%d)", len(provisional)
        )
        return provisional, provisional_scan
    logger.info(
        "universe_frozen_at_0925 symbols=%d scan_candidates=%d (provisional was %d) elapsed=%.1fs",
        len(rebuilt), len(latest_scan), len(provisional), _elapsed,
    )
    return rebuilt, latest_scan


# ---------------------------------------------------------------------------
# Eligibility hard exclusions (alt-agi EligibilityAssessment)
# ---------------------------------------------------------------------------

# alt-agi publishes eligibility 09:15-09:28 ET; one bounded fetch at the freeze and one at
# 09:30 (after the publication deadline). Neither may delay the OR window.
_ELIGIBILITY_FETCH_TIMEOUT_SECONDS = 8.0
# The orb_sessions stats merge also runs at 09:30; it must not hold up OR collection.
_ELIGIBILITY_PERSIST_TIMEOUT_SECONDS = 3.0
# After the 09:35:30 candidate freeze, re-read eligibility in the background while entries
# are open: a newer record can block entries (new exclusion) or lift a HALTED one.
_ELIGIBILITY_POST_FREEZE_INTERVAL_SECONDS = 300.0
# Post-freeze fast poll for alt-agi's CandidateRanking (see _fast_tier_poll).
_INTEL_FAST_POLL_SECONDS = 5.0
_INTEL_FAST_POLL_WINDOW_SECONDS = 90
# Only a halt can clear intraday; split / liquidity exclusions are data-quality reasons
# that do not change within a session and stay sticky.
_ELIGIBILITY_LIFTABLE_REASON = "HALTED"
_ELIGIBILITY_RESUMED_HALT_STATUSES = frozenset({"RESUMED_TODAY", "RESUMED"})
# A lift needs POSITIVE evidence the halt is over: a COMPLETE record whose halt_status
# says not halted / resumed. INSUFFICIENT_DATA records (halts feed down) mark symbols
# eligible with halt_status=UNKNOWN — that is not evidence and must never lift.
_ELIGIBILITY_CLEAR_HALT_STATUSES = frozenset({"NOT_HALTED"}) | _ELIGIBILITY_RESUMED_HALT_STATUSES
_ELIGIBILITY_LIFT_RECORD_STATUS = "COMPLETE"
_ELIGIBILITY_MAX_LIMITATIONS = 50


def _parse_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else None


def _eligibility_record_order(res: EligibilityFetch, stats: dict[str, Any]) -> str:
    """Order ``res`` against the record last applied: "newer" | "older" | "same" | "unknown".

    "newer" needs proof: ``res`` supersedes the applied record, or both carry a
    recorded_at and ``res`` is strictly later. Only a "newer" record can lift.
    """
    prev_iid = stats.get("intelligence_id")
    if prev_iid is None:
        return "unknown"
    if res.intelligence_id == prev_iid:
        return "same"
    if res.supersedes_id and res.supersedes_id == prev_iid:
        return "newer"
    new_ts, prev_ts = _parse_ts(res.recorded_at), _parse_ts(stats.get("recorded_at"))
    if new_ts is not None and prev_ts is not None:
        return "newer" if new_ts > prev_ts else "older"
    return "unknown"


def _eligibility_lift_reason(
    prev_reasons: list[str], entry: tuple[bool, list[str]] | None, halt_status: str | None,
    hard: frozenset[str], record_status: str | None = _ELIGIBILITY_LIFT_RECORD_STATUS,
) -> str | None:
    """Why a HALTED-only exclusion can be lifted ("ELIGIBLE" | "HALT_RESUMED"), else None.

    Requires a COMPLETE record and a halt_status of NOT_HALTED / RESUMED_TODAY; an
    UNKNOWN or missing halt_status keeps the exclusion (last known status was HALTED).
    """
    if record_status != _ELIGIBILITY_LIFT_RECORD_STATUS:
        return None
    if halt_status not in _ELIGIBILITY_CLEAR_HALT_STATUSES:
        return None
    prev_hard = set(prev_reasons) & hard
    if prev_hard != {_ELIGIBILITY_LIFTABLE_REASON}:  # split/illiquid (or unknown) → sticky
        return None
    if entry is None:  # not assessed by the newer record → unknown, keep
        return None
    eligible, reasons = entry
    if set(reasons) & (hard - {_ELIGIBILITY_LIFTABLE_REASON}):  # now split/illiquid → keep
        return None
    if eligible:
        return "ELIGIBLE"
    if halt_status in _ELIGIBILITY_RESUMED_HALT_STATUSES:
        return "HALT_RESUMED"
    return None


def _append_limitation(stats: dict[str, Any], text: str) -> None:
    """Dedup + cap: the 5-minute post-freeze loop would otherwise append the same
    fail-open line ~75 times per session."""
    lims: list[str] = stats.setdefault("limitations", [])
    if text in lims:
        return
    if len(lims) >= _ELIGIBILITY_MAX_LIMITATIONS:
        if lims[-1] != "…truncated":
            lims.append("…truncated")
        return
    lims.append(text)


def eligibility_exclusions_enabled(session: ORBSessionState | None = None) -> bool:
    """ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS, and the eligibility_exclusion AI lever is not
    disabled for the session (ALT_AGI_LEVERS_ENABLED / ALT_AGI_LEVERS_DISABLED)."""
    if not bool(getattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS", True)):
        return False
    return session is None or LEVER_ELIGIBILITY_EXCLUSION not in session.agi_levers_disabled


def eligibility_hard_reasons() -> frozenset[str]:
    return parse_hard_reasons(getattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_HARD_REASONS", None))


async def _load_eligibility_exclusions(
    session_date: date,
    stage: str,
    session: ORBSessionState | None = None,
    after_candidate_freeze: bool = False,
) -> dict[str, list[str]]:
    """Fetch alt-agi eligibility and merge hard exclusions into sess.eligibility_excluded.

    Returns the newly excluded {symbol: reasons}. A later record can add exclusions; a
    provably NEWER record (supersedes the applied one, or a later recorded_at) lifts a
    HALTED-only exclusion when the symbol is now eligible or its halt_status is resumed.
    SPLIT_WITHIN_2_SESSIONS / ILLIQUID exclusions are sticky for the session. Lifting
    clears the entry-gate block; it never re-adds a symbol already removed from the
    universe list (sess.eligibility_dropped). After the candidate freeze
    (``after_candidate_freeze``) only candidates are lifted. FAIL OPEN: flag off,
    no consumer, fetch error/timeout, or a missing/stale/malformed/non-deterministic
    record → no new exclusions, a warning, and an ELIGIBILITY_<STATUS> limitation in
    session_stats["eligibility"]. Never raises.
    """
    sess = session if session is not None else _sess()
    if not eligibility_exclusions_enabled(sess):
        return {}
    res = await _fetch_eligibility_record(session_date, sess)

    stats = sess.session_stats.setdefault("eligibility", {})
    stats.setdefault("excluded", {})
    stats.setdefault("limitations", [])
    stats["hard_reasons"] = sorted(eligibility_hard_reasons())
    hard = eligibility_hard_reasons()

    if not res.ok:
        detail = "; ".join(res.limitations) if res.limitations else ""
        lim = f"ELIGIBILITY_{res.status}@{stage}: no exclusions applied (fail open)" + (
            f" — {detail}" if detail else ""
        )
        _append_limitation(stats, lim[:300])
        if stats.get("status") != "APPLIED":  # an earlier stage's exclusions stay in force
            stats["status"] = res.status
        logger.warning(
            "eligibility_fail_open stage=%s status=%s intelligence_id=%s — no exclusions%s",
            stage, res.status, res.intelligence_id, f" ({detail})" if detail else "",
        )
        return {}

    order = _eligibility_record_order(res, stats)
    lifted_stats: dict[str, Any] = stats.setdefault("lifted", {})
    if order == "newer":
        _lift_eligibility_exclusions(res, stage, hard, lifted_stats, sess, after_candidate_freeze)

    excluded = eligibility_exclusions(res.symbols, hard)
    new = {
        s: r for s, r in excluded.items()
        if s not in sess.eligibility_excluded
        # a stale read-back (same/older record) must not undo a lift
        and not (s in lifted_stats and order in ("same", "older"))
    }
    sess.eligibility_excluded.update(new)
    for sym, reasons in sorted(new.items()):
        lifted_stats.pop(sym, None)
        logger.warning(
            "eligibility_excluded symbol=%s reasons=%s stage=%s intelligence_id=%s",
            sym, ",".join(reasons), stage, res.intelligence_id,
        )
    stats["status"] = "APPLIED"
    stats["applied_stage"] = stats.get("applied_stage") or stage
    if order != "older":
        stats["intelligence_id"] = res.intelligence_id
        stats["recorded_at"] = res.recorded_at
    stats["record_status"] = res.record_status
    stats["assessed"] = len(res.symbols or {})
    stats["excluded"] = {s: list(r) for s, r in sorted(sess.eligibility_excluded.items())}
    if res.record_status != "COMPLETE":
        _append_limitation(
            stats,
            f"ELIGIBILITY_RECORD_{res.record_status}@{stage}: halt status unknown upstream; "
            "split/liquidity exclusions applied (no HALTED lifts from this record)",
        )
    logger.info(
        "eligibility_applied stage=%s intelligence_id=%s status=%s assessed=%d new_excluded=%d "
        "total_excluded=%d hard_reasons=%s",
        stage, res.intelligence_id, res.record_status, len(res.symbols or {}), len(new),
        len(sess.eligibility_excluded), ",".join(sorted(hard)),
    )
    return new


async def _fetch_eligibility_record(session_date: date, sess: ORBSessionState) -> EligibilityFetch:
    """Bounded alt-agi eligibility fetch; never raises (fail-open statuses instead)."""
    fetch = getattr(sess.intel_consumer, "fetch_eligibility", None)
    if fetch is None:
        return EligibilityFetch(status="NOT_CONFIGURED")
    try:
        res = await asyncio.wait_for(
            fetch(session_date.isoformat()), timeout=_ELIGIBILITY_FETCH_TIMEOUT_SECONDS
        )
        if not isinstance(res, EligibilityFetch):
            res = EligibilityFetch(status="MALFORMED", limitations=["unexpected result type"])
    except Exception as exc:  # noqa: BLE001 — alt-agi input fails open (includes TimeoutError)
        res = EligibilityFetch(status="UNAVAILABLE", limitations=[f"fetch failed: {exc!r}"])
    return res


def _lift_eligibility_exclusions(
    res: EligibilityFetch,
    stage: str,
    hard: frozenset[str],
    lifted_stats: dict[str, Any],
    sess: ORBSessionState,
    after_candidate_freeze: bool,
) -> None:
    """A provably newer record lifts HALTED-only exclusions (candidates only after the freeze)."""
    cand_syms = {c.get("symbol") for c in sess.candidates if isinstance(c, dict)}
    for sym, prev in sorted(sess.eligibility_excluded.items()):
        if after_candidate_freeze and sym not in cand_syms:
            continue
        why = _eligibility_lift_reason(
            prev, (res.symbols or {}).get(sym), res.halt_status.get(sym), hard,
            record_status=res.record_status,
        )
        if why is None:
            continue
        del sess.eligibility_excluded[sym]
        lifted_stats[sym] = {
            "reason": why, "stage": stage, "intelligence_id": res.intelligence_id,
            "previous_reasons": list(prev),
        }
        if sym in sess.eligibility_dropped:
            lifted_stats[sym]["universe_dropped"] = True
        logger.warning(
            "eligibility_lifted symbol=%s reason=%s stage=%s intelligence_id=%s "
            "previous_reasons=%s universe_dropped=%s",
            sym, why, stage, res.intelligence_id, ",".join(prev),
            sym in sess.eligibility_dropped,
        )


def _drop_eligibility_excluded(
    universe: list[dict[str, Any]],
    excluded: dict[str, list[str]] | set[str],
    stage: str,
    dropped_into: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Remove excluded symbols from a universe list; never adds.

    Dropped symbols are recorded in ``dropped_into`` (sess.eligibility_dropped) so a later
    lift cannot re-admit them to the universe.
    """
    if not excluded:
        return universe
    kept = [u for u in universe if u.get("symbol") not in excluded]
    dropped = [u.get("symbol") for u in universe if u.get("symbol") in excluded]
    if dropped_into is not None:
        dropped_into.update(str(s) for s in dropped if s)
    if dropped:
        logger.info(
            "eligibility_universe_dropped stage=%s dropped=%s kept=%d", stage, dropped, len(kept)
        )
    return kept


async def _persist_eligibility_stats(session: ORBSessionState | None = None) -> None:
    """Merge session_stats["eligibility"] into orb_sessions.session_stats. Non-fatal.

    Bounded by _ELIGIBILITY_PERSIST_TIMEOUT_SECONDS: it runs on the 09:30 critical path,
    so a slow/locked DB is logged and skipped (the in-memory exclusions stay in force and
    the heartbeat/EOD session_stats write carries them later).
    """
    sess = session if session is not None else _sess()
    elig = sess.session_stats.get("eligibility")
    if not sess.session_id or not elig:
        return
    payload = json.dumps(elig, default=str)

    async def _write() -> None:
        async with _sessions.begin() as db:
            await db.execute(
                text("""
                    UPDATE orb_sessions
                    SET session_stats = COALESCE(session_stats, '{}'::jsonb)
                                        || jsonb_build_object('eligibility', CAST(:e AS jsonb))
                    WHERE id = :sid
                """),
                {"sid": sess.session_id, "e": payload},
            )

    try:
        await asyncio.wait_for(_write(), timeout=_ELIGIBILITY_PERSIST_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            "eligibility_stats_persist_timeout timeout=%s — continuing without persisting",
            _ELIGIBILITY_PERSIST_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort stats write; exclusions stay in memory
        logger.warning("eligibility_stats_persist_failed err=%r", exc)


async def _eligibility_post_freeze_loop(
    session_date: date, session: ORBSessionState | None = None
) -> None:
    """Background re-check after the candidate freeze while entries are open.

    Each pass is the bounded fetch in _load_eligibility_exclusions (fail open) plus the
    bounded stats persist; new exclusions block entries, lifts clear the entry gate for
    candidates only. Never raises (except cancellation at EOD teardown).
    """
    sess = session if session is not None else _sess()
    while sess.new_entries_open:
        await asyncio.sleep(_ELIGIBILITY_POST_FREEZE_INTERVAL_SECONDS)
        if not sess.new_entries_open:
            break
        try:
            await _load_eligibility_exclusions(
                session_date, "post_freeze", session=sess, after_candidate_freeze=True
            )
            await _persist_eligibility_stats(session=sess)
        except Exception as exc:  # defensive: the helpers already never raise (bug if reached)
            logger.warning("eligibility_post_freeze_recheck_failed err=%r", exc, exc_info=True)


def start_eligibility_recheck(
    session_date: date, session: ORBSessionState | None = None
) -> asyncio.Task[None] | None:
    """Start the post-freeze re-check loop (fresh session and F9 restore path alike)."""
    sess = session if session is not None else _sess()
    if not eligibility_exclusions_enabled(sess) or getattr(
        sess.intel_consumer, "fetch_eligibility", None
    ) is None:
        return None
    task = asyncio.create_task(
        _eligibility_post_freeze_loop(session_date, session=sess),
        name="orb-eligibility-recheck",
    )
    sess.background_tasks.add(task)
    task.add_done_callback(sess.background_tasks.discard)
    return task


def _remember_scan_sectors(
    sess: ORBSessionState, scan_candidates: list[dict[str, Any]], universe: list[dict[str, Any]]
) -> None:
    """Keep symbol → sector from the premarket scan for the full-universe sector cap."""
    if not full_universe_enabled():
        return
    for row in [*(scan_candidates or []), *(universe or [])]:
        sym = row.get("symbol") if isinstance(row, dict) else None
        sector = str(row.get("sector") or "").strip() if isinstance(row, dict) else ""
        if sym and sector:
            sess.full_universe_sectors[sym] = sector


async def _build_provisional_universe(
    session_date: date, executor: Executor, feed: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Pre-market universe from the alt-agi scan, else ADV top-30.

    Returns (scan_candidates, universe, adv_cache); adv_cache is the ADV list when it was
    already built (fallback or thin-scan prefetch), so the top-up needs no second fetch.
    """
    scan_candidates = await _fetch_premarket_scan_symbols(session_date.isoformat())
    adv_cache: list[dict[str, Any]] = []
    if not scan_candidates:
        logger.info("universe_strategy: no premarket scan available — using ADV top-30")
        universe = await build_universe(session_date, executor, feed=feed)
        return scan_candidates, universe, list(universe)
    logger.info("universe_strategy: using premarket scan (%d candidates)", len(scan_candidates))
    universe = await build_universe_from_premarket_scan(
        scan_candidates, session_date, executor, feed=feed
    )
    if not universe:
        logger.warning("premarket_scan_universe_empty — falling back to ADV")
        universe = await build_universe(session_date, executor, feed=feed)
        adv_cache = list(universe)
    elif len(universe) < int(getattr(settings, "ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE", 20) or 0):
        # thin scan: build the ADV list now (pre-market, off the 09:25-09:30 path) so
        # the post-freeze top-up needs no network call
        try:
            adv_cache = await asyncio.wait_for(
                build_universe(session_date, executor, feed=feed),
                timeout=_ADV_TOP_UP_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 — fail open: top-up retries after the freeze
            logger.warning("universe_top_up_prefetch_failed err=%r", exc)
    return scan_candidates, universe, adv_cache


async def _build_fresh_universe(
    session_date: date,
    executor: Executor,
    session: ORBSessionState | None = None,
) -> tuple[list[dict[str, Any]], list[Any], dict[str, list[int]]] | None:
    """Build the ORB universe from pre-market scan or ADV fallback.

    Returns (universe, symbols_with_baseline, baseline) or None if empty.
    Also persists session and pre-market scan to DB via helper functions.
    """
    sess = session if session is not None else _sess()
    feed = sess.resolved_feed

    # Full-universe RVOL (opt-in): eligible universe + 14-session OR baselines are built in
    # the background so the premarket build below is not delayed; consumed at 09:35:30.
    # A late start (worker started/restarted at or after 09:00 ET) skips the prep: it would
    # contend on the shared data rate limiter with the 09:25 freeze rebuild and the OR
    # baseline fetch below. The premarket universe is used for the session.
    if full_universe_enabled() and prep_start_too_late(session_date):
        logger.warning(
            "full_universe_prep_skipped reason=LATE_START cutoff=%s ET — using the premarket "
            "universe for this session", PREP_LATEST_START_ET.strftime("%H:%M"),
        )
    elif full_universe_enabled():
        sess.full_universe_task = asyncio.create_task(
            asyncio.wait_for(
                prepare_full_universe(session_date, executor, feed=feed),
                timeout=settings.ALTOGUARDA_ORB_FULL_UNIVERSE_PREP_TIMEOUT_SECONDS,
            ),
            name="orb-full-universe-prep",
        )

    # PRE-MARKET (~08:00): provisional universe — catalyst-first from alt-agi, else ADV.
    # Kept only as the fallback for the 09:25 freeze below.
    scan_candidates, universe, adv_cache = await _build_provisional_universe(
        session_date, executor, feed
    )

    _remember_scan_sectors(sess, scan_candidates, universe)

    # UNIVERSE FREEZE (09:25 ET): rebuild from the latest non-superseded alt-agi scan
    # (alt-agi re-scans 09:15-09:25). Keeps the provisional universe on any failure.
    universe, scan_candidates = await _refreeze_universe_from_latest_scan(
        session_date, executor, feed, universe, scan_candidates
    )

    _remember_scan_sectors(sess, scan_candidates, universe)

    # THIN-SCAN TOP-UP: the strategy's edge is ranking a broad universe by opening-range
    # RVOL at 09:35; a 1-3 name scan would trade only those (plus SPY/QQQ). Fill up to
    # ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE stocks from the ADV top-30 (same price / ADV / ATR
    # filters); every name still faces the 09:35 RVOL ranking and all entry gates.
    universe = await _top_up_thin_universe(universe, session_date, executor, feed, adv_cache)

    # ELIGIBILITY (alt-agi, 09:15-09:28 ET): drop halted / split-distorted / illiquid names.
    # Only removes; fails open (no exclusions) when the record is unavailable.
    if eligibility_exclusions_enabled(sess):
        await _load_eligibility_exclusions(session_date, "freeze_0925", session=sess)
        universe = _drop_eligibility_excluded(
            universe, sess.eligibility_excluded, "freeze_0925", sess.eligibility_dropped
        )

    # Add SPY/QQQ ETF floor candidates
    await _add_etf_floor_to_universe(universe, session_date, executor, feed)
    universe = _fit_stream_cap(universe)

    if not universe:
        logger.warning("EMPTY_UNIVERSE session=%s", session_date)
        return None

    # IEX share of full-market volume, for scaling the OR liquidity cap
    try:
        await attach_iex_volume_share(universe, session_date, executor)
    except Exception as exc:  # noqa: BLE001 — optional liquidity scaling, fail-open
        logger.warning("iex_volume_share_failed err=%s — liquidity cap uses raw IEX volume", exc)

    # Fetch OR baselines for WebSocket stream tracking
    symbols = [u["symbol"] for u in universe]
    baseline = await fetch_or_baseline(symbols, session_date, executor, feed=feed)
    symbols_with_baseline = [s for s in symbols if s in baseline]
    logger.info(
        "universe=%d symbols_with_baseline=%d",
        len(symbols),
        len(symbols_with_baseline),
    )

    # Persist session + pre-market scan to DB
    await _persist_session_and_scan(session_date, universe, scan_candidates, session=sess)
    await _persist_eligibility_stats(session=sess)

    # Event-risk recording (alt-agi eligibility + event calendar): background, fail open;
    # observe-only — exclusions above are the only eligibility enforcement.
    start_event_risk_log(
        session_date, "freeze_0925",
        [str(u["symbol"]) for u in universe if u.get("symbol")] + sorted(sess.eligibility_dropped), session=sess,
    )

    return universe, symbols_with_baseline, baseline


async def _apply_full_universe_selection(
    session_date: date,
    executor: Executor,
    stream: Any,
    universe: list[dict[str, Any]],
    symbols_with_baseline: list[Any],
    baseline: dict[str, Any],
    session: ORBSessionState | None = None,
) -> tuple[list[dict[str, Any]], list[Any], dict[str, Any], bool]:
    """At 09:35:30, swap the premarket universe for the paper's top-20 RVOL selection.

    Returns (universe, symbols_with_baseline, baseline, applied). On ANY failure — prep
    not finished, prep failed, fetch timeout, low coverage, nothing with RVOL >= 1,
    persistence error — returns the premarket inputs unchanged with applied=False.
    """
    sess = session if session is not None else _sess()
    task = sess.full_universe_task
    unchanged = (universe, symbols_with_baseline, baseline, False)
    if task is None:
        return unchanged
    if not task.done():
        task.cancel()
        logger.warning("full_universe_fallback reason=PREP_NOT_READY_AT_0935")
        return unchanged
    try:
        fu = task.result()
    except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 — done task: cancelled / timeout / any prep error → fallback
        logger.warning("full_universe_fallback reason=PREP_FAILED err=%r", exc)
        return unchanged
    if fu is None:
        logger.warning("full_universe_fallback reason=PREP_EMPTY")
        return unchanged

    _t0 = asyncio.get_running_loop().time()
    try:
        sel = await asyncio.wait_for(
            select_full_universe(
                fu, universe, baseline, session_date, executor, feed=sess.resolved_feed,
                sectors=sess.full_universe_sectors,
                # dropped names stay out even if lifted since (never re-added after 09:25)
                excluded=frozenset(sess.eligibility_excluded) | frozenset(
                    sess.eligibility_dropped
                ),
            ),
            timeout=settings.ALTOGUARDA_ORB_FULL_UNIVERSE_OR_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 — includes TimeoutError; premarket universe kept
        logger.warning(
            "full_universe_fallback reason=SELECT_FAILED err=%r elapsed=%.1fs",
            exc, asyncio.get_running_loop().time() - _t0,
        )
        return unchanged
    if sel is None:
        return unchanged

    new_syms = [u["symbol"] for u in sel.universe if u["symbol"] in sel.baseline]
    try:
        # Re-subscribe BEFORE persisting: if the switch fails, the DB must not already
        # claim universe_source=full_universe_rvol (or carry re-labelled upserted rows).
        # A DB failure after a successful re-subscribe is undone by the stream restore below.
        if stream is not None:
            await stream.replace_symbols(new_syms[:STREAM_SYMBOL_CAP], symbol_cap=STREAM_SYMBOL_CAP)
        if sess.session_id:
            async with _sessions.begin() as db:
                await _insert_universe_rows(db, sess.session_id, sel.universe, upsert=True)
                await _persist_universe_source(db, sess.session_id, "full_universe_rvol")
    except Exception as exc:
        logger.warning("full_universe_fallback reason=APPLY_FAILED err=%r", exc, exc_info=True)
        if stream is not None:
            try:
                await stream.replace_symbols(
                    list(symbols_with_baseline[:STREAM_SYMBOL_CAP]), symbol_cap=STREAM_SYMBOL_CAP
                )
            except Exception as exc2:
                logger.error("full_universe_stream_restore_failed err=%r", exc2, exc_info=True)
        return unchanged

    for sym, snap in sel.or_data.items():
        sess.or_data[sym] = snap
    sess.universe_source = "full_universe_rvol"
    sess.session_stats["universe_source"] = "full_universe_rvol"
    logger.info(
        "universe_source=full_universe_rvol symbols=%d stream=%d elapsed=%.2fs",
        len(sel.universe), len(new_syms), asyncio.get_running_loop().time() - _t0,
    )
    return sel.universe, new_syms, sel.baseline, True


async def _session_or_collection_branch(
    session_date: date,
    executor: Executor,
    session_close: datetime,
    universe: list[dict[str, Any]],
    symbols_with_baseline: list[Any],
    baseline: dict[str, Any],
    session: ORBSessionState | None = None,
) -> tuple[datetime, asyncio.Task[None] | None]:
    """Collect OR, finalize candidates, fetch intel. Returns (finalized_at, stream_task)."""
    sess = session if session is not None else _sess()
    # Determine OR window times
    or_start = _et(session_date, time(9, 30))
    finalize_target = _et(session_date, time(9, 35, 30))

    # Connect IEX stream using BreakoutCallback — replaces the former _on_breakout closure.
    # finalized_at starts None; set_finalized() is called after OR collection is complete.
    _brk_ctx = BreakoutCallback(session=sess, executor=executor, session_close=session_close)
    # finalized_at is a property of _brk_ctx — will be set after finalize_candidates()
    stream, stream_task = _start_or_stream(symbols_with_baseline, executor, _brk_ctx, sess)

    # Wait for OR window to open (09:30 ET)
    await _wait_until(or_start)
    logger.info("or_window_open")

    universe, symbols_with_baseline = await _recheck_eligibility_at_open(
        session_date, universe, symbols_with_baseline, sess
    )

    # Wait until finalize target (09:35:30 ET)
    await _wait_until(finalize_target)
    logger.info("or_window_closed — finalizing")

    await _collect_and_freeze_candidates(
        session_date, executor, stream, universe, symbols_with_baseline, baseline, sess
    )
    await _load_sector_rotation_state(executor, session_date, sess)

    # Open the entry window — BreakoutCallback becomes active from this point
    _brk_ctx.set_finalized(datetime.now(UTC))

    # Post-freeze eligibility re-check (background; cancelled with background_tasks at EOD)
    start_eligibility_recheck(session_date, session=sess)
    # Event-risk recording for the frozen candidates (background, observe-only)
    start_event_risk_log(
        session_date, "candidate_freeze",
        [str(c["symbol"]) for c in sess.candidates if isinstance(c, dict) and c.get("symbol")], session=sess,
    )
    finalized_at = _brk_ctx.finalized_at  # for return value and logging
    # (do NOT call stream.finalize_opening_range again — already done above)

    logger.info(
        "or_collection_complete candidates=%d session=%s finalized_at=%s",
        len(sess.candidates),
        sess.session_id[:8] if sess.session_id else "none",
        (finalized_at or datetime.now(UTC)).isoformat(),
    )
    logger.info("candidates_finalized count=%d", len(sess.candidates))
    orb_candidates.set(len(sess.candidates))

    await _set_canonical_snap_id(sess)
    await _start_post_freeze_intel(sess)

    return finalized_at or datetime.now(UTC), stream_task


def _start_or_stream(
    symbols_with_baseline: list[Any],
    executor: Executor,
    brk_ctx: BreakoutCallback,
    sess: ORBSessionState,
) -> tuple[Any, asyncio.Task[None] | None]:
    """Connect the IEX stream (breakouts dispatched via ``brk_ctx``). Returns (stream, task);
    both None when the stream module is unavailable (REST polling for the OR)."""
    from app.orb_entry import on_breakout_handler

    _ORBStream: type | None = None
    try:
        from app.brokers.orb_stream import ORBStream as _ORBStreamCls

        _ORBStream = _ORBStreamCls
    except ImportError:
        logger.warning("orb_stream unavailable — using REST polling for OR")

    if _ORBStream is None:
        return None, None
    stream = _ORBStream(
        symbols=symbols_with_baseline[:STREAM_SYMBOL_CAP],
        api_key=settings.ALPACA_KEY_ID,
        api_secret=settings.ALPACA_SECRET_KEY,
        on_breakout=lambda evt: asyncio.ensure_future(on_breakout_handler(evt, brk_ctx)),
        on_status=lambda s, c: on_trading_status(s, c, sess, executor),
    )
    stream_task = asyncio.create_task(stream.run(), name="orb-iex-stream")
    return stream, stream_task


async def _recheck_eligibility_at_open(
    session_date: date,
    universe: list[dict[str, Any]],
    symbols_with_baseline: list[Any],
    sess: ORBSessionState,
) -> tuple[list[dict[str, Any]], list[Any]]:
    """Eligibility re-check after alt-agi's 09:28 publication deadline: a record that missed
    the 09:25 freeze (or a re-publication) can still remove symbols before candidates are
    frozen; entries in excluded symbols are refused by orb_risk.check_entry_allowed."""
    if not eligibility_exclusions_enabled(sess):
        return universe, symbols_with_baseline
    if await _load_eligibility_exclusions(session_date, "recheck_0930", session=sess):
        universe = _drop_eligibility_excluded(
            universe, sess.eligibility_excluded, "recheck_0930", sess.eligibility_dropped
        )
        symbols_with_baseline = [
            s for s in symbols_with_baseline if s not in sess.eligibility_excluded
        ]
    await _persist_eligibility_stats(session=sess)
    return universe, symbols_with_baseline


async def _collect_and_freeze_candidates(
    session_date: date,
    executor: Executor,
    stream: Any,
    universe: list[dict[str, Any]],
    symbols_with_baseline: list[Any],
    baseline: dict[str, Any],
    sess: ORBSessionState,
) -> None:
    """09:35:30: optional full-universe swap, OR collection, candidate freeze (sets
    sess.candidates)."""
    # Full-universe RVOL selection (opt-in): replaces universe/baseline/stream symbols with
    # the paper's top-20 RVOL names; keeps the premarket universe on any failure.
    universe, symbols_with_baseline, baseline, _full = await _apply_full_universe_selection(
        session_date, executor, stream, universe, symbols_with_baseline, baseline, session=sess
    )

    # Collect OR data via REST batch + finalize from stream (or REST fallback)
    if not _full:
        await _collect_or_rest_batch(session_date, universe, executor, session=sess)
    await _finalize_or_from_stream(stream, symbols_with_baseline, session_date, session=sess)

    # Step 3: compute and persist candidates  (F2: no db.commit inside)
    async with _sessions.begin() as db:
        sess.candidates = await finalize_candidates(
            db,
            sess.session_id,
            sess.or_data,
            baseline,
            universe,
            session=sess,
        )
    from app.desk_events import emit as desk_emit  # noqa: PLC0415

    desk_emit("session.go_nogo", sess.session_date, go=bool(sess.candidates),
              candidates=[c["symbol"] for c in sess.candidates], universe=len(universe),
              entries_open=bool(sess.new_entries_open))
    if stream is not None:
        unstreamed = [c["symbol"] for c in sess.candidates if c["symbol"] not in stream._symbols]
        if unstreamed:
            logger.error("candidates_not_streamed symbols=%s — these cannot trigger", unstreamed)


async def _load_sector_rotation_state(
    executor: Executor, session_date: date, sess: ORBSessionState
) -> None:
    """Fetch sector rotation filter state BEFORE setting finalized_at so the
    very first breakout processed by on_breakout_handler already has sector state.
    Non-blocking: failure returns {} which means filter passes (fail-open)."""
    try:
        sess.sector_sma_state = await fetch_sector_sma_state(executor, session_date)
        _sectors_above = sum(1 for v in sess.sector_sma_state.values() if v)
        _sectors_total = len(sess.sector_sma_state)
        logger.info(
            "sector_rotation_state sectors_above_sma=%d/%d",
            _sectors_above,
            _sectors_total,
        )
    except Exception as exc:  # noqa: BLE001 — optional filter, fail-open (logged)
        logger.warning("sector_rotation_fetch_failed err=%s — filter disabled", exc)
        sess.sector_sma_state = {}


async def _set_canonical_snap_id(sess: ORBSessionState) -> None:
    """Build canonical candidate snapshot identity from committed DB data."""
    if not (sess.candidates and sess.session_id):
        return
    async with _sessions() as _snap_db:
        _frozen_at_committed = await _snap_db.scalar(
            text("SELECT frozen_at FROM orb_sessions WHERE id=:sid"),
            {"sid": sess.session_id},
        )
    if _frozen_at_committed is None:
        logger.warning("canonical_snap_id: orb_sessions.frozen_at is null — intel disabled")
        sess.cand_snap_id = None
        sess.cand_digest = None
        return
    sess.cand_snap_id = candidate_snap_id(
        sess.session_id, _frozen_at_committed, alt_orb.config()["digest"]
    )
    sess.cand_digest = candidate_content_digest(
        sess.candidates, sess.session_id, alt_orb.config()["digest"]
    )
    logger.info(
        "canonical_snap_id=%s digest=%s",
        (sess.cand_snap_id or "")[:12],
        (sess.cand_digest or "")[:12],
    )


async def _start_post_freeze_intel(sess: ORBSessionState) -> None:
    """Initial tier fetch at the freeze, then the fast poll, the catalyst-veto poll and the
    4-minute tier refresh (all alt-agi inputs; fail-open throughout)."""
    # Initial intelligence fetch at freeze time (09:35:30 ET).
    # alt-agi's pipeline hasn't had time to import CANDIDATES + run ranking yet,
    # so this call almost always returns all "unranked" (fail-open).
    _tiers = await _fetch_intel_tiers_at_freeze(
        sess.candidates, sess.cand_snap_id or "", session=sess
    )

    # Fast poll: alt-agi publishes the ranking seconds after it imports the CANDIDATES
    # snapshot (typically ~15 s after the 09:35:30 freeze), but the first entries
    # fire at ~09:36 — before the 4-minute refresh below. Without this, the morning's
    # first trades (usually most of the day's) carried tier "unranked", which hides
    # the gate's attribution (and model haircut) exactly where it matters. Poll every
    # _INTEL_FAST_POLL_SECONDS for up to _INTEL_FAST_POLL_WINDOW_SECONDS, bypassing the
    # cached miss, and stop as soon as any candidate has a tier. Fail-open throughout.
    if sess.cand_snap_id and not any(t != "unranked" for t in (_tiers or {}).values()):
        _fast = asyncio.create_task(
            _poll_intel_tiers_after_freeze(list(sess.candidates), sess.cand_snap_id or "", session=sess),
            name="intel-tier-fast-poll",
        )
        sess.background_tasks.add(_fast)
        _fast.add_done_callback(sess.background_tasks.discard)

    # catalyst_veto lever: SEC filings that land after the freeze (priced offering,
    # PIPE, delisting, ...) veto the symbol for the rest of the session. Skip-only,
    # fail-open, bypassed when the lever is disabled.
    start_catalyst_veto_poll(session=sess)

    if sess.cand_snap_id:
        # Cancel any prior refresh task before scheduling a new one (e.g. intraday rescan)
        _prior_refresh = sess.intel_refresh_task
        if _prior_refresh is not None and not _prior_refresh.done():
            _prior_refresh.cancel()
        sess.intel_refresh_task = asyncio.create_task(
            _delayed_tier_refresh(list(sess.candidates), sess.cand_snap_id or "", sess),
            name="intel-tier-refresh",
        )


async def _delayed_tier_refresh(
    candidates: list[dict[str, Any]], snap_id: str, sess: ORBSessionState
) -> None:
    """Delayed re-fetch: a second tier refresh 4 minutes after freeze.

    By then alt-agi will have imported the CANDIDATES snapshot and completed
    the opportunity-ranking pipeline (~2-3 min total). The re-fetch updates
    sess.intel_tier so the intelligence gate is active for the rest of the session.
    """
    await asyncio.sleep(240)  # 4 minutes
    if sess.new_entries_open and snap_id:
        logger.info("intel_tier_refresh: re-fetching tiers (pipeline should be done by now)")
        await _fetch_intel_tiers_at_freeze(candidates, snap_id, session=sess)


_CATALYST_VETO_ALERT_AFTER = 3   # consecutive failed polls → one warning alert


def start_catalyst_veto_poll(session: ORBSessionState | None = None) -> bool:
    """Start the background catalyst-veto poll (fresh session after the freeze, and the F9
    restore path). Returns whether it started (lever enabled and alt-agi configured)."""
    sess = session if session is not None else _sess()
    if (
        LEVER_CATALYST_VETO in sess.agi_levers_disabled
        or sess.intel_consumer is None
        or not getattr(sess.intel_consumer, "api_configured", False)
    ):
        return False
    task = asyncio.create_task(_poll_catalyst_vetoes(session=sess), name="catalyst-veto-poll")
    sess.background_tasks.add(task)
    task.add_done_callback(sess.background_tasks.discard)
    return True


def _catalyst_stats(sess: ORBSessionState) -> dict[str, Any]:
    stats = sess.session_stats.get("catalyst_veto")
    if not isinstance(stats, dict):
        stats = {"polls": 0, "errors": 0, "vetoed": {}, "last_poll": None, "last_error": None}
        sess.session_stats["catalyst_veto"] = stats
    return stats


async def refresh_catalyst_vetoes(session: ORBSessionState | None = None) -> dict[str, list[str]]:
    """One catalyst-veto poll: ask alt-agi about candidates not yet entered or vetoed and
    merge new vetoes into sess.catalyst_vetoed (sticky). Returns the new vetoes. Never
    raises: on any failure nothing is vetoed (fail-open) and the error is counted."""
    sess = session if session is not None else _sess()
    stats = _catalyst_stats(sess)
    pending = sorted({
        str(c.get("symbol")).upper() for c in sess.candidates if c.get("symbol")
    } - set(sess.session_entries) - set(sess.catalyst_vetoed))
    if not pending:
        return {}
    stats["polls"] = int(stats.get("polls") or 0) + 1
    stats["last_poll"] = datetime.now(UTC).isoformat()
    try:
        assert sess.intel_consumer is not None
        found = await sess.intel_consumer.fetch_catalyst_vetoes(sess.session_date.isoformat(), pending)
    except Exception as exc:  # noqa: BLE001 — fail open
        stats["errors"] = int(stats.get("errors") or 0) + 1
        stats["consecutive_errors"] = int(stats.get("consecutive_errors") or 0) + 1
        stats["last_error"] = type(exc).__name__
        logger.warning("catalyst_veto_poll_failed err=%s (fail-open: no veto)", type(exc).__name__)
        if stats["consecutive_errors"] == _CATALYST_VETO_ALERT_AFTER:
            from app.alerting import fire  # noqa: PLC0415
            fire("catalyst_veto_unavailable",
                 f"catalyst veto polls failed {stats['consecutive_errors']}x in a row "
                 f"({type(exc).__name__}) — fail-open, entries are not vetoed",
                 severity="warning")
        return {}
    stats["consecutive_errors"] = 0
    new = {s: r for s, r in found.items() if s in pending}
    for sym, reasons in sorted(new.items()):
        sess.catalyst_vetoed[sym] = list(reasons)
        logger.warning("catalyst_veto symbol=%s reasons=%s", sym, ",".join(reasons) or "-")
    stats["vetoed"] = {s: list(r) for s, r in sorted(sess.catalyst_vetoed.items())}
    return new


async def _poll_catalyst_vetoes(session: ORBSessionState | None = None) -> None:
    """Poll every ALT_AGI_CATALYST_VETO_POLL_SECONDS while entries are open."""
    sess = session if session is not None else _sess()
    interval = max(15.0, float(settings.ALT_AGI_CATALYST_VETO_POLL_SECONDS or 60.0))
    while sess.new_entries_open:
        await refresh_catalyst_vetoes(session=sess)
        await asyncio.sleep(interval)
    logger.info("catalyst_veto_poll: entries closed — stopping (vetoed=%s)",
                ",".join(sorted(sess.catalyst_vetoed)) or "-")


async def _poll_intel_tiers_after_freeze(
    candidates: list[dict[str, Any]], snap_id: str, session: ORBSessionState | None = None,
) -> None:
    """Fast post-freeze poll for alt-agi's CandidateRanking (updates sess.intel_tier).

    alt-agi publishes the ranking seconds after it imports the CANDIDATES snapshot
    (typically ~15 s after the 09:35:30 freeze), but the first entries fire at
    ~09:36, before the 4-minute refresh. Polls every _INTEL_FAST_POLL_SECONDS for up
    to _INTEL_FAST_POLL_WINDOW_SECONDS, bypassing the consumer's cached miss, and stops
    as soon as any candidate has a tier. Fail-open (the fetch never raises).
    """
    sess = session if session is not None else _sess()
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + _INTEL_FAST_POLL_WINDOW_SECONDS
    while loop.time() < deadline and sess.new_entries_open:
        await asyncio.sleep(_INTEL_FAST_POLL_SECONDS)
        tiers = await _fetch_intel_tiers_at_freeze(candidates, snap_id, session=sess, fresh=True)
        if any(t != "unranked" for t in (tiers or {}).values()):
            logger.info("intel_tier_fast_poll: ranking applied %.0fs after freeze",
                        loop.time() - started)
            return
    logger.info("intel_tier_fast_poll: no ranking within %ds — the 4-min refresh will retry",
                _INTEL_FAST_POLL_WINDOW_SECONDS)
