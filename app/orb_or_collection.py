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

from app.config import settings
from app.execution.base import Executor
from app.execution.intents import ORBSessionState
from app.orb_utilities import _et
from app.research import alt_orb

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

        # IEX RVOL: computed from OR volume vs 14-day IEX baseline at the same time.
        # Accurate within the IEX universe but represents only ~5% of the consolidated
        # tape — systematically understates real RVOL, especially for large-cap stocks.
        # For symbols without 14-day IEX history (recently listed or low IEX coverage),
        # iex_rv is None — TV RVOL carries the candidate if it qualifies.
        iex_rv = alt_orb.rvol(snap["or_volume"], baseline[sym]) if sym in baseline else None

        # TV RVOL: TradingView pre-market relative_volume_10d_calc (full consolidated
        # tape, SIP-equivalent). Present only for candidates from the pre-market scan.
        # Pre-market RVOL is the leading indicator that creates the opening range spike
        # the ORB strategy is designed to trade — research confirms strong correlation
        # (>0.75) between pre-market RVOL and 09:30-09:35 opening RVOL for gap stocks.
        tv_rv: Decimal | None = u.get("tv_rvol")

        # Effective RVOL: take the higher of the two data sources.
        # For catalyst-first candidates: TV RVOL is authoritative (full tape).
        # For ADV fallback candidates: IEX RVOL only (tv_rv is None).
        # Using max() means a stock that qualifies on either source is included —
        # never exclude a catalyst stock because IEX underrepresented its OR volume.
        if tv_rv is not None and tv_rv > 0:
            effective_rv = max(iex_rv or Decimal("0"), tv_rv)
            rvol_source = "tv" if tv_rv >= (iex_rv or Decimal("0")) else "iex"
        else:
            effective_rv = iex_rv or Decimal("0")
            rvol_source = "iex"

        if effective_rv is None or effective_rv < threshold:
            logger.debug(
                "candidate_filtered symbol=%s reason=RVOL_BELOW_THRESHOLD "
                "effective_rvol=%s iex_rvol=%s tv_rvol=%s source=%s",
                sym,
                effective_rv,
                iex_rv,
                tv_rv,
                rvol_source,
            )
            continue

        # OR range validity filter — ATR-scaled max (research-confirmed superior to price %)
        range_ok, range_reason = alt_orb.is_range_valid(snap["or_high"], snap["or_low"], atr=atr)
        if not range_ok:
            logger.debug("candidate_filtered symbol=%s reason=%s", sym, range_reason)
            continue
        or_high = snap["or_high"]
        entry_lim = alt_orb.entry_limit_price(or_high, atr)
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
                "rvol": effective_rv,  # best available RVOL; used for ranking
                "is_bullish": snap["is_bullish"],
                "atr14": atr,
                "entry_limit": entry_lim,
                "stop_reference": stop_ref,
                "prior_close": u["prior_close"],
                "vwap_or": vwap_or,
            }
        )
        logger.debug(
            "candidate_qualified symbol=%s effective_rvol=%s source=%s iex=%s tv=%s",
            sym,
            effective_rv,
            rvol_source,
            iex_rv,
            tv_rv,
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
                     or_open, or_high, or_low, or_close, or_volume,
                     rvol, rvol_rank, is_bullish, atr14,
                     entry_limit, stop_reference, source, observed_at, finalized_at)
                VALUES
                    (:id, :sid, :symbol, :asset_id,
                     :or_open, :or_high, :or_low, :or_close, :or_volume,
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


async def _fetch_intel_tiers_at_freeze(
    candidates: list[dict[str, Any]], cand_snap_id: str, session: ORBSessionState | None = None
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

    if not cand_snap_id:
        logger.debug("intel_tier_fetch: no snap_id — skipping (all candidates unranked)")
        return {}

    try:
        _fetch_fn = getattr(sess.intel_consumer, "fetch_candidate_ranking", None)
        if _fetch_fn is None:
            return {}
        ranking = await _fetch_fn(
            candidate_snapshot_id=cand_snap_id,
            strategy_id=alt_orb.ID,
        )
        threshold = float(getattr(settings, "ALT_AGI_GATE_THRESHOLD", 0.5) or 0.5)
        _tier_fn = getattr(sess.intel_consumer, "get_candidate_tiers", None)
        if _tier_fn is None:
            return {}
        tiers = _tier_fn(candidates, ranking, threshold=threshold)
        sess.intel_tier = tiers
        sess.intel_fetch_time = datetime.now(UTC)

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
        return dict(tiers) if tiers else {}
    except Exception as exc:
        logger.warning("intel_tier_fetch_failed err=%s — all candidates proceed (fail-open)", exc)
        sess.intel_tier = {}
        return {}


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
                    limit=10,
                )
                for sym, sym_bars in bars.items():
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
            except Exception as exc:
                logger.warning("or_rest_batch: failed batch_start=%d err=%s", i, exc)
            await asyncio.sleep(0.1)
        logger.info(
            "or_rest_batch: got OR data for %d/%d symbols",
            sum(1 for s in all_syms if s in sess.or_data),
            len(all_syms),
        )
    except Exception as exc:
        logger.warning("or_rest_batch: overall error err=%s — using WebSocket OR data only", exc)


async def _finalize_or_from_stream(
    stream: Any,
    symbols_with_baseline: list[Any],
    session_date: date,
    session: ORBSessionState | None = None,
) -> None:
    """Finalize opening range data from the IEX WebSocket stream or REST fallback (F1).

    Two-step process to ensure correct finalization:
    1. Call stream.finalize_opening_range() to move accumulator → finalized state.
       Attempts REST recovery for symbols missing from the WebSocket feed.
    2. Read back the finalized data into sess.or_data.
    For REST-only mode (stream=None), fetches all symbols via REST directly.
    """
    sess = session if session is not None else _sess()
    from app.brokers.orb_stream import fetch_rest_opening_range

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
            rest_snap = None
            if sym not in stream._accum:
                try:
                    rest_snap = await fetch_rest_opening_range(
                        sym,
                        session_date,
                        settings.ALPACA_KEY_ID,
                        settings.ALPACA_SECRET_KEY,
                        feed=sess.resolved_feed,
                    )
                except Exception as exc:
                    logger.debug("rest_or_recovery_failed sym=%s err=%s", sym, exc)
            stream.finalize_opening_range(sym, rest_snap)
        for sym in symbols_with_baseline:
            snap = stream.get_opening_range(sym)
            if snap:
                sess.or_data[sym] = _snap_to_dict(snap)
    else:
        for sym in symbols_with_baseline:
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
            except Exception as exc:
                logger.debug("rest_or_failed sym=%s err=%s", sym, exc)
