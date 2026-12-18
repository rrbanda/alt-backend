"""Full-universe RVOL selection — the paper's candidate selection (opt-in).

Zarattini, Barbon & Aziz (2024, SSRN 4729284) rank ALL eligible US stocks
(price > $5, 14d average volume >= 1M shares, ATR14 > $0.50) by opening-range
relative volume (09:30-09:35 volume / average 09:30-09:35 volume of the prior 14
sessions) and trade the top 20 with RVOL >= 1.

The default worker pre-narrows to ~28 symbols at 09:25 from a premarket scan,
before RVOL exists, because the IEX websocket carries at most 30 symbols. The
stream is only needed for *breakout detection after 09:35*, though: the opening
range itself can be read for every eligible symbol in one batched REST pass at
09:35. This module does exactly that, behind ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL:

  premarket  prepare_full_universe(): assets → daily bars (SIP, 100 symbols per
             request) → PUBLISHED_RULE floors → IEX volume share → 14-session IEX
             09:30-09:35 baselines (orb_volume_baseline cache; cold ~16 requests per
             100 symbols, warm ~1).
  09:35:30   select_full_universe(): batched 1-minute bars 09:30-09:34 for every
             eligible symbol (ceil(N/100) requests, bounded concurrency), RVOL,
             top 20 with RVOL >= 1 → handed to the existing OR/entry machinery and
             the stream is re-subscribed to only those symbols (+ ETF floor).

Any failure, timeout or thin coverage returns None and the caller keeps the
premarket universe. Request counts and timings are logged on every run.
"""

from __future__ import annotations

import asyncio
import functools
import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

import structlog

from app.brokers.orb_stream import or_window_bars
from app.config import settings
from app.orb_universe import (
    BARS_SYMBOLS_PER_REQUEST,
    DAILY_BARS_PAGE_LIMIT,
    ETF_FLOOR_SYMBOLS,
    _filter_assets_by_bars,
    attach_iex_volume_share,
    fetch_daily_bars,
    fetch_or_baseline,
)
from app.orb_utilities import _et
from app.research import alt_orb

logger = structlog.get_logger(__name__)

SOURCE = "full_universe_rvol"

# Premarket preparation is skipped when the worker starts at/after this ET time (late
# start / restart). Prep issues hundreds of data requests on the executor's shared rate
# limiter; started this late it would compete with the 09:25 freeze rebuild and the OR
# baseline fetch the premarket universe depends on. The current universe is kept.
PREP_LATEST_START_ET = time(9, 0)


def prep_start_too_late(session_date: date, now: datetime | None = None) -> bool:
    """True when premarket preparation must be skipped (start at/after 09:00 ET)."""
    now = now if now is not None else datetime.now(UTC)
    return now >= _et(session_date, PREP_LATEST_START_ET)

# Exchange-traded products are not common stock (paper: CRSP share codes 10/11). Alpaca's
# us_equity class has no ETF flag, so exclude by issuer/product words in the asset name.
# Deliberately conservative: "Trust" alone is NOT excluded (REITs are common stock).
_ETP_NAME = re.compile(
    r"\b(ETF|ETFs|ETN|ETNs|ETP)\b|ProShares|Direxion|iShares|SPDR|Invesco QQQ|VanEck|"
    r"Global X|WisdomTree|GraniteShares|Leveraged|Ultra ?(Pro|Short)|\b[23]X\b|"
    r"Index Fund|Volatility|Bitcoin Trust|Ether(eum)? Trust",
    re.IGNORECASE,
)


def looks_like_etp(name: str | None) -> bool:
    return bool(name) and bool(_ETP_NAME.search(name or ""))


@dataclass
class FullUniverse:
    """Premarket result: eligible symbols and their 14-session IEX OR baselines."""

    session_date: date
    eligible: dict[str, dict[str, Any]]  # symbol → universe item (atr14, prior_close, ...)
    baseline: dict[str, list[int]]  # symbol → 14 IEX 09:30-09:35 volumes
    timings: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def rankable(self) -> list[str]:
        return sorted(s for s in self.eligible if s in self.baseline)


@dataclass
class Selection:
    universe: list[dict[str, Any]]  # selected stocks (+ ETF floor) in universe-item shape
    baseline: dict[str, list[int]]
    or_data: dict[str, dict[str, Any]]  # symbol → OR snapshot for every selected symbol
    ranked: list[tuple[str, Decimal]]  # full RVOL ranking (>= threshold), for logs/analytics
    timings: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)


def expected_or_requests(n_symbols: int, per_request: int = BARS_SYMBOLS_PER_REQUEST) -> int:
    """Bars requests needed at 09:35 — 5 one-minute bars × 100 symbols fits one page."""
    return math.ceil(max(0, n_symbols) / max(1, per_request))


def expected_baseline_requests(
    n_symbols: int, sessions_missing: int, per_request: int = BARS_SYMBOLS_PER_REQUEST
) -> int:
    """fetch_or_baseline cost: one request per missing weekday per 100 symbols."""
    return sessions_missing * math.ceil(max(0, n_symbols) / max(1, per_request))


# ---------------------------------------------------------------------------
# Premarket preparation
# ---------------------------------------------------------------------------


async def prepare_full_universe(
    session_date: date, executor: Any, feed: str = "iex"
) -> FullUniverse | None:
    """Build the eligible universe and its OR baselines. Returns None on failure."""
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    timings: dict[str, float] = {}
    counts: dict[str, int] = {}
    try:
        assets = await executor.get_assets(status="active", asset_class="us_equity")
        common = [
            a for a in assets
            if a.get("tradable")
            and a.get("status") == "active"
            and a.get("exchange") not in ("OTC",)
            and a.get("class", "us_equity") == "us_equity"
            and a.get("symbol") not in ETF_FLOOR_SYMBOLS
            and not looks_like_etp(a.get("name"))
        ]
        counts["assets"] = len(assets)
        counts["common"] = len(common)
        timings["assets_s"] = loop.time() - t0

        t1 = loop.time()
        syms = [a["symbol"] for a in common]
        bars = await fetch_daily_bars(executor, syms, session_date, 45)
        counts["daily_bar_requests"] = expected_or_requests(len(syms))
        eligible_rows = _filter_assets_by_bars(syms, bars, {a["symbol"]: a for a in common})
        timings["daily_bars_s"] = loop.time() - t1
        counts["eligible"] = len(eligible_rows)
        if not eligible_rows:
            logger.warning("full_universe_prep_empty session=%s", session_date)
            return None

        t2 = loop.time()
        try:
            await attach_iex_volume_share(eligible_rows, session_date, executor)
        except Exception as exc:  # noqa: BLE001 — optional refinement; raw IEX cap is the fallback
            logger.warning("full_universe_iex_share_failed err=%s — raw IEX liquidity cap", exc)
        timings["iex_share_s"] = loop.time() - t2

        t3 = loop.time()
        eligible = {u["symbol"]: u for u in eligible_rows}
        baseline = await fetch_or_baseline(sorted(eligible), session_date, executor, feed=feed)
        floor = Decimal(settings.ALTOGUARDA_ORB_FULL_UNIVERSE_MIN_IEX_OR_BASELINE)
        thin = [s for s, v in baseline.items() if Decimal(sum(v)) / Decimal(len(v)) < floor]
        for s in thin:
            baseline.pop(s, None)
        timings["baseline_s"] = loop.time() - t3
        counts["with_baseline"] = len(baseline)
        counts["thin_baseline_dropped"] = len(thin)
    except Exception as exc:
        logger.warning(
            "full_universe_prep_failed err=%r elapsed=%.1fs — premarket universe only",
            exc, loop.time() - t0, exc_info=True,
        )
        return None

    timings["total_s"] = loop.time() - t0
    fu = FullUniverse(session_date, eligible, baseline, timings, counts)
    logger.info(
        "full_universe_prepared session=%s assets=%d common=%d eligible=%d rankable=%d "
        "thin_dropped=%d timings=%s",
        session_date, counts["assets"], counts["common"], counts["eligible"],
        len(fu.rankable), counts["thin_baseline_dropped"],
        {k: round(v, 2) for k, v in timings.items()},
    )
    return fu


# ---------------------------------------------------------------------------
# 09:35 batched OR fetch and ranking
# ---------------------------------------------------------------------------


def _or_snapshot(sym_bars: list[dict[str, Any]]) -> dict[str, Any]:
    opens = [Decimal(str(b["o"])) for b in sym_bars]
    closes = [Decimal(str(b["c"])) for b in sym_bars]
    return {
        "or_open": opens[0],
        "or_high": max(Decimal(str(b["h"])) for b in sym_bars),
        "or_low": min(Decimal(str(b["l"])) for b in sym_bars),
        "or_close": closes[-1],
        "or_volume": sum(int(b["v"]) for b in sym_bars),
        "is_bullish": closes[-1] > opens[0],
    }


async def fetch_or_bars_batched(
    symbols: list[str],
    session_date: date,
    executor: Any,
    feed: str = "iex",
    per_request: int | None = None,
    concurrency: int | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """09:30-09:34 one-minute bars for every symbol → OR snapshots.

    ceil(N / per_request) requests, at most `concurrency` in flight, all paced by the
    executor's shared data limiter. A failed chunk is logged and skipped (partial data);
    the caller decides whether coverage is sufficient.
    """
    per = max(1, per_request or settings.ALTOGUARDA_ORB_FULL_UNIVERSE_SYMBOLS_PER_REQUEST)
    conc = concurrency or settings.ALTOGUARDA_ORB_FULL_UNIVERSE_CONCURRENCY
    sem = asyncio.Semaphore(max(1, conc))
    start = _et(session_date, time(9, 30)).isoformat()
    end = _et(session_date, time(9, 34)).isoformat()  # inclusive end: bars 09:30-09:34
    chunks = [symbols[i : i + per] for i in range(0, len(symbols), per)]
    out: dict[str, dict[str, Any]] = {}
    stats = {"requests": len(chunks), "failed_requests": 0}

    async def _one(chunk: list[str]) -> None:
        async with sem:
            try:
                bars = await executor.get_bars(
                    chunk, start, end, timeframe="1Min", feed=feed, limit=DAILY_BARS_PAGE_LIMIT
                )
            except Exception as exc:  # noqa: BLE001 — per-chunk best-effort; coverage gate decides
                stats["failed_requests"] += 1
                logger.warning("full_universe_or_chunk_failed first=%s err=%s", chunk[0], exc)
                return
        for sym, raw in bars.items():
            kept = or_window_bars(raw, session_date)
            if kept:
                out[sym] = _or_snapshot(kept)

    await asyncio.gather(*(_one(c) for c in chunks))
    return out, stats


def _norm_sector(raw: Any) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip()
    return val or None


SECTOR_MAP_PATH = Path(__file__).resolve().parent / "research" / "data" / "orb_sector_map.json"
SECTOR_MAP_MAX_AGE_DAYS = 45  # refresh with scripts/refresh_sector_map.py


@functools.lru_cache(maxsize=1)
def load_sector_map(path: Path = SECTOR_MAP_PATH) -> dict[str, str]:
    """Checked-in symbol → sector reference (TradingView taxonomy, same as the scan).

    Gives the full-universe sector cap coverage for names outside the premarket scan.
    Missing or unreadable → {} (the cap then only sees scan sectors). A stale map is
    still used — sectors rarely change — but logged so it gets refreshed.
    """
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        sectors = {str(k).upper(): str(v) for k, v in (doc.get("sectors") or {}).items() if v}
    except Exception as exc:  # noqa: BLE001 — optional reference file; fails open to scan sectors
        logger.warning("sector_map_unavailable path=%s err=%r — scan sectors only", path, exc)
        return {}
    as_of = doc.get("as_of")
    try:
        age = (datetime.now(UTC).date() - date.fromisoformat(str(as_of))).days
    except ValueError:
        age = None
    if age is None or age > SECTOR_MAP_MAX_AGE_DAYS:
        logger.warning("sector_map_stale as_of=%s age_days=%s — run scripts/refresh_sector_map.py",
                       as_of, age)
    return sectors


def take_top_with_sector_cap(
    ranked: list[tuple[str, Decimal]],
    n: int,
    cap: int,
    sector_of: dict[str, str | None],
    unknown_cap: int | None = None,
) -> tuple[list[tuple[str, Decimal]], list[str], list[str]]:
    """Top ``n`` of ``ranked`` with at most ``cap`` names per sector. Pure.

    Unknown-sector symbols share one bucket capped at ``unknown_cap``; ``None`` leaves
    them uncapped (only when no sector reference exists — capping them then would
    collapse the list). Returns (top, cap_skipped, unknown_sector_taken).
    """
    counts: dict[str, int] = {}
    top: list[tuple[str, Decimal]] = []
    skipped: list[str] = []
    unknown: list[str] = []
    for sym, rv in ranked:
        if len(top) >= n:
            break
        sector = sector_of.get(sym)
        if sector:
            if counts.get(sector, 0) >= cap:
                skipped.append(sym)
                continue
            counts[sector] = counts.get(sector, 0) + 1
        else:
            if unknown_cap is not None and len(unknown) >= unknown_cap:
                skipped.append(sym)
                continue
            unknown.append(sym)
        top.append((sym, rv))
    return top, skipped, unknown


def rank_by_rvol(
    or_snaps: dict[str, dict[str, Any]],
    baseline: dict[str, list[int]],
    exclude: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[str, Decimal]]:
    """All symbols with RVOL >= RULE_MANIFEST rvol_threshold, sorted (-RVOL, symbol). Pure."""
    threshold = alt_orb.RULE_MANIFEST["rvol_threshold"][0]
    ranked: list[tuple[str, Decimal]] = []
    for sym, snap in or_snaps.items():
        if sym in exclude or sym not in baseline:
            continue
        rv = alt_orb.rvol(int(snap["or_volume"]), baseline[sym])
        if rv is not None and rv >= threshold:
            ranked.append((sym, rv))
    ranked.sort(key=lambda x: (-x[1], x[0]))
    return ranked


def _selection_sectors(
    ranked: list[tuple[str, Decimal]],
    fu: FullUniverse,
    prior: dict[str, dict[str, Any]],
    scan_sectors: dict[str, str],
    ref_sectors: dict[str, str],
) -> dict[str, str | None]:
    """Sector per ranked symbol: eligibility row, premarket item, scan, then reference map."""
    return {
        sym: _norm_sector(fu.eligible.get(sym, {}).get("sector"))
        or _norm_sector((prior.get(sym) or {}).get("sector"))
        or _norm_sector(scan_sectors.get(sym))
        or _norm_sector(ref_sectors.get(sym.upper()))
        for sym, _ in ranked
    }


def _take_top_logged(
    ranked: list[tuple[str, Decimal]],
    n: int,
    cap: int,
    sector_of: dict[str, str | None],
    unknown_cap: int | None,
) -> tuple[list[tuple[str, Decimal]], list[str], list[str]]:
    """take_top_with_sector_cap plus the cap-skip / unknown-sector log lines."""
    top, cap_skipped, unknown_sector = take_top_with_sector_cap(
        ranked, n, cap, sector_of, unknown_cap=unknown_cap
    )
    if cap_skipped:
        logger.info(
            "full_universe_sector_cap_skip cap=%d skipped=%s",
            cap, [f"{s}:{sector_of.get(s)}" for s in cap_skipped],
        )
    if unknown_sector:
        logger.warning(
            "full_universe_sector_unknown count=%d/%d symbols=%s bucket_cap=%s — not in "
            "eligibility data, premarket scan or sector map", len(unknown_sector), len(top),
            unknown_sector, unknown_cap if unknown_cap is not None else "none (no sector map)",
        )
    return top, cap_skipped, unknown_sector


def _assemble_selection(
    top: list[tuple[str, Decimal]],
    fu: FullUniverse,
    prior: dict[str, dict[str, Any]],
    sector_of: dict[str, str | None],
    etf_items: list[dict[str, Any]],
    fallback_baseline: dict[str, list[int]],
    or_snaps: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, list[int]], dict[str, dict[str, Any]]]:
    """Universe items, baselines and OR data for the selected symbols plus the ETF floor."""
    universe: list[dict[str, Any]] = []
    baseline: dict[str, list[int]] = {}
    or_data: dict[str, dict[str, Any]] = {}
    for rank, (sym, rv) in enumerate(top, 1):
        item = dict(fu.eligible[sym])
        # Premarket scan stays as a feature/prior: carry its fields (sector, tv_rvol, ...)
        # on overlap, but the full-universe statistics (ATR, prior close) win.
        for k, v in (prior.get(sym) or {}).items():
            item.setdefault(k, v)
        if not _norm_sector(item.get("sector")) and sector_of.get(sym):
            item["sector"] = sector_of[sym]
        item.update(
            rank=rank, from_full_universe=True, full_universe_rvol=rv,
            in_premarket_universe=sym in prior,
        )
        universe.append(item)
        baseline[sym] = fu.baseline[sym]
        or_data[sym] = or_snaps[sym]
    for etf in etf_items:
        universe.append(etf)
        if etf["symbol"] in fallback_baseline:
            baseline[etf["symbol"]] = fallback_baseline[etf["symbol"]]
        if etf["symbol"] in or_snaps:
            or_data[etf["symbol"]] = or_snaps[etf["symbol"]]
    return universe, baseline, or_data


async def select_full_universe(
    fu: FullUniverse,
    fallback_universe: list[dict[str, Any]],
    fallback_baseline: dict[str, list[int]],
    session_date: date,
    executor: Any,
    feed: str = "iex",
    sectors: dict[str, str] | None = None,
    excluded: set[str] | frozenset[str] = frozenset(),
) -> Selection | None:
    """Batched OR fetch for every rankable symbol, top-20 RVOL, merged with the ETF floor.

    The RULE_MANIFEST max_names_per_sector cap (6) applies to the selection exactly as it
    does to the scan universe. Sector comes from the eligibility row, else the premarket
    universe item, else ``sectors`` (symbol → sector from the premarket scan). Symbols
    with no known sector are uncapped; how many were selected that way is logged.

    ``excluded`` (alt-agi eligibility hard exclusions) are removed from the ranking, exactly
    like the paper's eligibility floors: an excluded symbol can never be selected.

    Returns None (→ keep the premarket universe) when coverage is below
    ALTOGUARDA_ORB_FULL_UNIVERSE_MIN_COVERAGE or nothing reaches RVOL >= 1.
    """
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    rankable = fu.rankable
    if not rankable:
        logger.warning("full_universe_select_skipped reason=NO_RANKABLE_SYMBOLS")
        return None
    etf_items = [u for u in fallback_universe if u.get("is_etf_floor")]
    etf_syms = {u["symbol"] for u in etf_items}
    fetch_syms = rankable + sorted(s for s in etf_syms if s not in fu.eligible)

    or_snaps, stats = await fetch_or_bars_batched(fetch_syms, session_date, executor, feed)
    fetch_s = loop.time() - t0
    coverage = sum(1 for s in rankable if s in or_snaps) / len(rankable)
    min_cov = settings.ALTOGUARDA_ORB_FULL_UNIVERSE_MIN_COVERAGE
    if coverage < min_cov:
        logger.warning(
            "full_universe_select_rejected reason=LOW_COVERAGE coverage=%.2f min=%.2f "
            "requests=%d failed=%d fetch_s=%.2f — keeping premarket universe",
            coverage, min_cov, stats["requests"], stats["failed_requests"], fetch_s,
        )
        return None

    ranked = rank_by_rvol(or_snaps, fu.baseline, exclude=etf_syms | set(excluded))
    elig_skipped = sorted(
        s for s in excluded if s in or_snaps and s in fu.baseline and s not in etf_syms
    )
    if elig_skipped:
        logger.info("full_universe_eligibility_excluded symbols=%s", elig_skipped)
    n = int(alt_orb.RULE_MANIFEST["candidate_count"][0])
    cap = int(alt_orb.RULE_MANIFEST["max_names_per_sector"][0])
    prior = {u["symbol"]: u for u in fallback_universe}
    ref_sectors = load_sector_map()
    sector_of = _selection_sectors(ranked, fu, prior, sectors or {}, ref_sectors)
    # With the reference map loaded, unknowns are rare (new listings) and share one
    # capped bucket so they cannot bypass the cap; without it, stay uncapped.
    unknown_cap = cap if ref_sectors else None
    top, cap_skipped, unknown_sector = _take_top_logged(ranked, n, cap, sector_of, unknown_cap)
    if not top:
        logger.warning(
            "full_universe_select_rejected reason=NO_SYMBOL_RVOL_GE_THRESHOLD coverage=%.2f "
            "— keeping premarket universe", coverage,
        )
        return None

    universe, baseline, or_data = _assemble_selection(
        top, fu, prior, sector_of, etf_items, fallback_baseline, or_snaps
    )

    total_s = loop.time() - t0
    overlap = sum(1 for s, _ in top if s in prior)
    logger.info(
        "full_universe_selected rankable=%d with_or=%d coverage=%.2f rvol_ge_1=%d selected=%s "
        "overlap_with_premarket=%d/%d requests=%d failed=%d fetch_s=%.2f total_s=%.2f",
        len(rankable), len(or_snaps), coverage, len(ranked),
        [f"{s}:{float(r):.2f}" for s, r in top], overlap, len(top),
        stats["requests"], stats["failed_requests"], fetch_s, total_s,
    )
    return Selection(
        universe=universe,
        baseline=baseline,
        or_data=or_data,
        ranked=ranked,
        timings={"fetch_s": fetch_s, "total_s": total_s},
        counts={**stats, "rankable": len(rankable), "with_or": len(or_snaps),
                "rvol_ge_threshold": len(ranked), "overlap": overlap,
                "sector_cap_skipped": len(cap_skipped), "unknown_sector": len(unknown_sector),
                "eligibility_excluded": len(elig_skipped)},
    )


def full_universe_enabled() -> bool:
    return bool(getattr(settings, "ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL", False))
