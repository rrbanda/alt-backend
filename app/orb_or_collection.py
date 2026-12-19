"""ORB opening range collection and candidate finalization.

Functions for collecting OR data via WebSocket/REST and finalizing the
candidate set at 09:35 ET. All functions accept explicit session parameter.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.orb_stream import or_window_bars
from app.config import settings
from app.execution.base import Executor
from app.execution.intents import ORBSessionState
from app.orb_utilities import _et
from app.research import alt_orb
from app.services.intelligence_consumer import regime_size_factors, resolve_gate_threshold

logger = __import__("structlog").get_logger(__name__)


def _sess() -> ORBSessionState:
    """Return the active ORBSessionState from orb_worker, asserting it is not None."""
    from app.orb_worker import _sess as _worker_sess

    return _worker_sess()


def _compute_ranked_candidates(
    or_snapshots: dict[str, dict[str, Any]],
    universe_by_sym: dict[str, dict[str, Any]],
    baseline: dict[str, list[int]],
) -> list[dict[str, Any]]:
    """Compute RVOL, apply filters, rank top-20 by effective RVOL.

    Pure function — no I/O, no DB access, fully testable.
    Returns candidates with rvol_rank set (1=highest). Caller persists to DB.
    """
    candidates_raw: list[dict[str, Any]] = []
    threshold = alt_orb.RULE_MANIFEST["rvol_threshold"][0]

    for sym, snap in or_snapshots.items():
        if sym not in universe_by_sym:
            continue
        u = universe_by_sym[sym]
        atr = u["atr14"]

        # Opening-range RVOL, like for like: today's 09:30–09:35 IEX volume over the
        # 14-session average of 09:30–09:35 IEX volume. TradingView's relative volume
        # measures a different window on a different tape, so it is used only as the
        # pre-market scan filter (orb_scan) — never compared with or substituted for this.
        tv_rv: Decimal | None = u.get("tv_rvol")  # logged for analytics only
        iex_rv = alt_orb.rvol(snap["or_volume"], baseline[sym]) if sym in baseline else None
        if iex_rv is None:
            logger.debug("candidate_filtered symbol=%s reason=NO_IEX_BASELINE tv_rvol=%s",
                         sym, tv_rv)
            continue
        effective_rv = iex_rv
        # ETF floor names are watched every day regardless of RVOL; they rank by it.
        if effective_rv < threshold and not u.get("is_etf_floor"):
            logger.debug(
                "candidate_filtered symbol=%s reason=RVOL_BELOW_THRESHOLD "
                "iex_rvol=%s tv_rvol=%s",
                sym,
                iex_rv,
                tv_rv,
            )
            continue

        # The IEX feed carries a few percent of consolidated volume; the 1% liquidity
        # cap is meant against full-market OR volume. Scale by this symbol's IEX share.
        share = u.get("iex_volume_share")
        liquidity_volume = (
            int(Decimal(snap["or_volume"]) / Decimal(str(share)))
            if share and Decimal(str(share)) > 0
            else int(snap["or_volume"])
        )

        # OR range validity filter — ATR-scaled max (research-confirmed superior to price %)
        range_ok, range_reason = alt_orb.is_range_valid(snap["or_high"], snap["or_low"], atr=atr)
        if not range_ok:
            logger.debug("candidate_filtered symbol=%s reason=%s", sym, range_reason)
            continue
        or_high = snap["or_high"]
        entry_lim = alt_orb.entry_limit_price(or_high, atr)
        if entry_lim is None:
            logger.debug("candidate_filtered symbol=%s reason=no_tradable_entry_above_or_high", sym)
            continue
        # Use OR low as stop (structural invalidation level) instead of 0.10×ATR
        stop_ref = alt_orb.stop_at_or_low(snap["or_low"])
        # OR VWAP proxy: typical price = (high + low + close) / 3
        vwap_or = alt_orb.compute_vwap_or(or_high, snap["or_low"], snap["or_close"])
        candidates_raw.append(
            {
                "symbol": sym,
                "asset_id": u["asset_id"],
                "or_open": snap["or_open"],
                "or_high": or_high,
                "or_low": snap["or_low"],
                "or_close": snap["or_close"],
                "or_volume": snap["or_volume"],
                "liquidity_volume": liquidity_volume,  # estimated full-market OR volume
                "rvol": effective_rv,  # IEX OR RVOL; used for ranking
                "is_bullish": snap["is_bullish"],
                "atr14": atr,
                "entry_limit": entry_lim,
                "stop_reference": stop_ref,
                "prior_close": u["prior_close"],
                "vwap_or": vwap_or,
                # The sector-rotation gate (orb_universe.is_sector_allowed) reads this; without
                # it every candidate silently passed as "unknown sector".
                "sector": u.get("sector") or "",
                # Same flag the restore path derives from universe_source, so an ETF is
                # ordered the same way before and after a restart.
                "is_etf_floor": bool(u.get("is_etf_floor")),
            }
        )
        logger.debug(
            "candidate_qualified symbol=%s iex_rvol=%s tv_rvol=%s liquidity_volume=%d",
            sym,
            iex_rv,
            tv_rv,
            liquidity_volume,
        )

    candidates_raw.sort(key=lambda x: (-x["rvol"], x["symbol"]))
    top20 = candidates_raw[:20]
    for i, c in enumerate(top20):
        c["rvol_rank"] = i + 1
    return top20


async def finalize_candidates(
    db: AsyncSession,
    session_id: str,
    or_snapshots: dict[str, dict[str, Any]],
    baseline: dict[str, list[int]],
    universe: list[dict[str, Any]],
    session: ORBSessionState | None = None,
) -> list[dict[str, Any]]:
    """Compute RVOL, freeze top-20, persist orb_opening_ranges.
    F2: caller owns the transaction — do NOT call db.commit() here.
    """
    sess = session if session is not None else _sess()
    universe_by_sym = {u["symbol"]: u for u in universe}
    top20 = _compute_ranked_candidates(or_snapshots, universe_by_sym, baseline)

    for c in top20:
        or_id = hashlib.sha256(
            json.dumps([session_id, c["symbol"]], sort_keys=True).encode()
        ).hexdigest()
        await db.execute(
            text("""
                INSERT INTO orb_opening_ranges
                    (id, session_id, symbol, asset_id,
                     or_open, or_high, or_low, or_close, or_volume, liquidity_volume,
                     rvol, rvol_rank, is_bullish, atr14,
                     entry_limit, stop_reference, source, observed_at, finalized_at)
                VALUES
                    (:id, :sid, :symbol, :asset_id,
                     :or_open, :or_high, :or_low, :or_close, :or_volume, :liquidity_volume,
                     :rvol, :rvol_rank, :is_bullish, :atr14,
                     :entry_limit, :stop_reference, :source, now(), now())
                ON CONFLICT (session_id, symbol) DO NOTHING
            """),
            dict(
                id=or_id,
                sid=session_id,
                symbol=c["symbol"],
                asset_id=c["asset_id"],
                or_open=str(c["or_open"]),
                or_high=str(c["or_high"]),
                or_low=str(c["or_low"]),
                or_close=str(c["or_close"]),
                or_volume=c["or_volume"],
                liquidity_volume=c.get("liquidity_volume"),
                rvol=str(c["rvol"]),
                rvol_rank=c["rvol_rank"],
                is_bullish=c["is_bullish"],
                atr14=str(c["atr14"]),
                entry_limit=str(c["entry_limit"]) if c["entry_limit"] else None,
                stop_reference=str(c["stop_reference"]) if c["stop_reference"] else None,
                source=sess.resolved_feed,  # F6: resolved feed
            ),
        )
    await db.execute(
        text("UPDATE orb_sessions SET frozen_at=now(), candidate_count=:n WHERE id=:sid"),
        dict(n=len(top20), sid=session_id),
    )
    # F2: no db.commit() — caller's begin() will commit on successful exit
    logger.info("candidates_frozen session_id=%s count=%d", session_id[:16], len(top20))
    return top20


async def _refresh_market_regime(session: ORBSessionState | None = None) -> bool:
    """Fetch alt-agi MarketRegimeAssessment and update the session's regime factors.

    Timing: alt-agi publishes a premarket market-regime between 08:00 and 09:28 ET
    and supersedes it at the open (~09:35) with the opening gap. The worker's first
    call (pre-market) picks up the premarket record. This function is also called from _fetch_intel_tiers_at_freeze (09:35:30, 09:39:30 refresh,
    10:30 rescan, F9 restore), so entries are sized with the current regime.

    Fail-safe: when the fetch fails or returns nothing, the previously applied
    factors are KEPT (never reset upward). Returns True if factors were updated.
    """
    sess = session if session is not None else _sess()
    consumer = sess.intel_consumer
    if not consumer or not getattr(consumer, "enabled", False):
        return False
    fetch = getattr(consumer, "fetch_market_regime", None)
    if fetch is None:
        return False
    try:
        regime = await fetch()
    except Exception as exc:  # noqa: BLE001 — alt-agi input fails open (prior factors kept)
        logger.debug("market_regime fetch failed err=%s — keeping prior factors", exc)
        return False
    factors = regime_size_factors(regime)
    if factors is None:
        logger.debug(
            "market_regime unavailable — keeping direction=%.2f tail=%.2f",
            sess.agi_direction_multiplier, sess.agi_tail_multiplier,
        )
        return False
    sess.agi_direction_multiplier, sess.agi_tail_multiplier = factors
    sess.regime_multiplier = sess.agi_direction_multiplier * sess.agi_tail_multiplier
    sess.regime_fetched_at = datetime.now(UTC)
    logger.info(
        "market_regime: direction=%s direction_factor=%.2f tail_factor=%.2f multiplier=%.2f",
        regime.get("direction", "UNKNOWN") if isinstance(regime, dict) else "UNKNOWN",
        sess.agi_direction_multiplier, sess.agi_tail_multiplier, sess.regime_multiplier,
    )
    return True


async def _fetch_intel_tiers_at_freeze(
    candidates: list[dict[str, Any]], cand_snap_id: str, session: ORBSessionState | None = None,
    *, fresh: bool = False,
) -> dict[str, Any]:
    """Fetch intelligence ranking at candidate freeze time and return tier map.

    This is the ONLY point where intelligence is fetched per session.
    Intelligence answers "which candidates should be on today's watchlist?"
    before any breakouts occur — not "how much to trade?" after they fire.

    Fail-open: returns {} (all 'unranked') on any error so all candidates proceed.
    Timing: called immediately after orb_sessions.frozen_at is committed (~09:35:30 ET).
    """
    sess = session if session is not None else _sess()

    if not sess.intel_consumer or not getattr(sess.intel_consumer, "enabled", False):
        return {}

    # Refresh the market regime alongside every tier fetch: the pre-market (~08:55)
    # fetch precedes alt-agi's ~09:35 publication. Never raises; keeps prior factors
    # on failure. The post-freeze fast poll (fresh=True) skips it: it only waits for
    # the ranking, and the regime is refreshed by the freeze fetch and the 4-min refresh.
    if not fresh:
        await _refresh_market_regime(session=sess)

    if not cand_snap_id:
        logger.debug("intel_tier_fetch: no snap_id — skipping (all candidates unranked)")
        return {}

    try:
        _fetch_fn = getattr(sess.intel_consumer, "fetch_candidate_ranking", None)
        if _fetch_fn is None:
            return {}
        ranking = await (
            _fetch_fn(candidate_snapshot_id=cand_snap_id, strategy_id=alt_orb.ID,
                      bypass_miss_cache=True)
            if fresh
            else _fetch_fn(candidate_snapshot_id=cand_snap_id, strategy_id=alt_orb.ID)
        )
        threshold = resolve_gate_threshold(getattr(settings, "ALT_AGI_GATE_THRESHOLD", None))
        _tier_fn = getattr(sess.intel_consumer, "get_candidate_tiers", None)
        if _tier_fn is None:
            return {}
        tiers = _tier_fn(candidates, ranking, threshold=threshold)
        sess.intel_tier = tiers
        sess.intel_fetch_time = datetime.now(UTC)

        # Extract per-symbol predicted_return_pct and risk_estimate_pct
        _details_fn = getattr(sess.intel_consumer, "get_ranking_details", None)
        if _details_fn:
            sess.ranking_details = _details_fn(ranking)
        _tier_fn2 = getattr(sess.intel_consumer, "get_model_tier", None)
        if _tier_fn2:
            sess.intel_model_tier = _tier_fn2(ranking)

        approved = sum(1 for t in tiers.values() if t == "approved")
        doubtful = sum(1 for t in tiers.values() if t == "doubtful")
        unranked = sum(1 for t in tiers.values() if t == "unranked")
        logger.info(
            "intel_tiers_fetched snap=%s approved=%d doubtful=%d unranked=%d mode=%s threshold=%.2f",  # noqa: E501
            cand_snap_id[:12],
            approved,
            doubtful,
            unranked,
            getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled"),
            threshold,
        )
    except Exception as exc:  # noqa: BLE001 — alt-agi input fails open (all unranked)
        logger.warning("intel_tier_fetch_failed err=%s — all candidates proceed (fail-open)", exc)
        sess.intel_tier = {}
        return {}
    return dict(tiers) if tiers else {}


async def _collect_or_rest_batch(
    session_date: date,
    universe: list[dict[str, Any]],
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    """Fetch the first 5-min bar via REST for all universe symbols at OR close (09:35).

    Supplements WebSocket OR data — never overwrites data already in sess.or_data.
    Critical when the pre-market scan universe has 100-200 symbols (IEX WebSocket cap
    is 30, so REST batch fills in coverage for the remaining symbols).
    """
    sess = session if session is not None else _sess()
    try:
        or_start_str = _et(session_date, time(9, 30)).isoformat()
        or_end_str = _et(session_date, time(9, 35)).isoformat()
        all_syms = [u["symbol"] for u in universe]
        logger.info("or_rest_batch: fetching first 5-min bar for %d symbols", len(all_syms))
        for i in range(0, len(all_syms), 100):
            batch = all_syms[i : i + 100]
            try:
                bars = await executor.get_bars(
                    batch,
                    or_start_str,
                    or_end_str,
                    timeframe="1Min",
                    feed=sess.resolved_feed,
                    # Page size covers all bars in the batch (6 × 100 symbols): one request.
                    # limit=10 paged ~60 requests per 100 symbols through the shared limiter.
                    limit=10000,
                )
                for sym, raw_bars in bars.items():
                    sym_bars = or_window_bars(raw_bars, session_date)
                    if not sym_bars:
                        continue
                    opens = [Decimal(str(b["o"])) for b in sym_bars]
                    highs = [Decimal(str(b["h"])) for b in sym_bars]
                    lows = [Decimal(str(b["l"])) for b in sym_bars]
                    closes = [Decimal(str(b["c"])) for b in sym_bars]
                    vols = [int(b["v"]) for b in sym_bars]
                    sess.or_data[sym] = {
                        "or_open": opens[0],
                        "or_high": max(highs),
                        "or_low": min(lows),
                        "or_close": closes[-1],
                        "or_volume": sum(vols),
                        "is_bullish": closes[-1] > opens[0],
                    }
            except Exception as exc:  # noqa: BLE001 — one batch's data failure; others continue
                logger.warning("or_rest_batch: failed batch_start=%d err=%s", i, exc)
            await asyncio.sleep(0.1)
        logger.info(
            "or_rest_batch: got OR data for %d/%d symbols",
            sum(1 for s in all_syms if s in sess.or_data),
            len(all_syms),
        )
    except Exception as exc:
        logger.warning("or_rest_batch: overall error err=%s — using WebSocket OR data only", exc,
                       exc_info=True)


async def _finalize_or_from_stream(
    stream: Any,
    symbols_with_baseline: list[Any],
    session_date: date,
    session: ORBSessionState | None = None,
) -> None:
    """Finalize opening range data from the IEX WebSocket stream or REST fallback (F1).

    REST bars are authoritative whenever available (always, not only for the full-universe
    selection).

    Two-step process to ensure correct finalization:
    1. Call stream.finalize_opening_range() to move accumulator → finalized state.
       Attempts REST recovery for symbols missing from the WebSocket feed.
    2. Read back the finalized data into sess.or_data.
    For REST-only mode (stream=None), fetches all symbols via REST directly.
    """
    sess = session if session is not None else _sess()
    from app.brokers.orb_stream import OROpeningRange, fetch_rest_opening_range

    def _from_batch(sym: str) -> Any:
        d = sess.or_data.get(sym)
        if not d:
            return None
        return OROpeningRange(
            symbol=sym, or_open=d["or_open"], or_high=d["or_high"], or_low=d["or_low"],
            or_close=d["or_close"], or_volume=d["or_volume"], observed_at=datetime.now(UTC),
            is_bullish=d["is_bullish"], trade_count=0,
        )

    def _snap_to_dict(snap: Any) -> dict[str, Any]:
        return {
            "or_open": snap.or_open,
            "or_high": snap.or_high,
            "or_low": snap.or_low,
            "or_close": snap.or_close,
            "or_volume": snap.or_volume,
            "is_bullish": snap.is_bullish,
        }

    if stream:
        for sym in symbols_with_baseline:
            # REST 1-min bars cover the whole 09:30-09:35 window and are always fetched
            # first, so they are authoritative. The stream accumulator only starts at the
            # first trade it sees: a websocket gap or a restart mid-window would give a
            # narrowed range (false breakouts, stops too tight, RVOL understated). The
            # stream is used only when no REST range can be obtained.
            rest_snap = _from_batch(sym)  # already fetched by _collect_or_rest_batch
            if rest_snap is None:
                try:
                    rest_snap = await fetch_rest_opening_range(
                        sym,
                        session_date,
                        settings.ALPACA_KEY_ID,
                        settings.ALPACA_SECRET_KEY,
                        feed=sess.resolved_feed,
                    )
                except Exception as exc:  # noqa: BLE001 — per-symbol REST recovery; stream data used
                    logger.debug("rest_or_recovery_failed sym=%s err=%s", sym, exc)
            stream.finalize_opening_range(sym, rest_snap)
        for sym in symbols_with_baseline:
            snap = stream.get_opening_range(sym)
            if snap:
                sess.or_data[sym] = _snap_to_dict(snap)
    else:
        for sym in symbols_with_baseline:
            if sym in sess.or_data:
                continue  # already fetched by _collect_or_rest_batch
            try:
                snap = await fetch_rest_opening_range(
                    sym,
                    session_date,
                    settings.ALPACA_KEY_ID,
                    settings.ALPACA_SECRET_KEY,
                    feed=sess.resolved_feed,
                )
                if snap:
                    sess.or_data[sym] = _snap_to_dict(snap)
            except Exception as exc:  # noqa: BLE001 — per-symbol REST fetch; symbol has no OR
                logger.debug("rest_or_failed sym=%s err=%s", sym, exc)
