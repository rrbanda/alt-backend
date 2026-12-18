"""Stage-1 data download orchestration.

Download order:
  1. assets       — full universe, once
  2. daily        — split-adjusted daily bars, 2015-10-01 → latest
  3. prefilter    — ATR14/ADV14/prior_close per trading day, computed from daily bars
  4. opening5     — 5-min OR bars per trading day per pre-filter symbol
  5. minute       — 1-min intraday bars for top-40 candidates + SPY + QQQ per day

Each step is idempotent: manifest entries skip completed work.
Resumable at any step — re-run ``run_download`` after an interruption.

No look-ahead: prefilter for day d uses only bars with date < d.
Production atr14 function is used directly (spec §4.2).
"""

from __future__ import annotations

import bisect
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from backtest.alpaca_data import AlpacaClient
from backtest.cache import DATA_ROOT, Manifest, read_parquet, write_parquet
from backtest.calendar import trading_days

logger = logging.getLogger(__name__)

# Alpaca equity symbols: upper-case letters/digits, optional "." class suffix (BRK.B).
# The assets list also carries CUSIP-like codes ("609CVR022"), lower-case entries and
# "_DELISTED" placeholders; one of them in a 200-symbol batch makes Alpaca reject the
# whole request with 400, which silently dropped ~2,600 real symbols per year (XOM...).
_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.]*$")


def requestable_symbols(symbols: Iterable[str]) -> list[str]:
    """Symbols Alpaca's bars endpoint can accept (order preserved). Pure."""
    return [s for s in symbols if _SYMBOL_RE.match(str(s))]


def get_bars_resilient(
    client: AlpacaClient, batch: list[str], counter: list[int] | None = None, **kwargs: Any
) -> dict[str, list[dict]]:  # type: ignore[type-arg]
    """client.get_bars, splitting the batch on HTTP 400 so one bad symbol costs only
    itself, not its 199 neighbours. Other errors propagate. ``counter[0]`` counts
    requests made."""
    import httpx  # noqa: PLC0415

    try:
        if counter is not None:
            counter[0] += 1
        return dict(client.get_bars(batch, **kwargs))
    except httpx.HTTPStatusError as exc:
        if exc.response is None or exc.response.status_code != 400:
            raise
        if len(batch) == 1:
            logger.warning("bars: symbol %s rejected by Alpaca (400) — skipped", batch[0])
            return {}
        mid = len(batch) // 2
        out = get_bars_resilient(client, batch[:mid], counter, **kwargs)
        out.update(get_bars_resilient(client, batch[mid:], counter, **kwargs))
        return out

ET = ZoneInfo("America/New_York")

# ── Constants ────────────────────────────────────────────────────────────────

DAILY_START = date(2015, 10, 1)   # extra history so ATR14 exists from 2016-01-04
ASSETS_PATH = DATA_ROOT / "assets.parquet"
DAILY_DIR = DATA_ROOT / "daily"
# Unadjusted closes: absolute price thresholds ($5) must not see future splits.
DAILY_RAW_DIR = DATA_ROOT / "daily_raw"
PREFILTER_DIR = DATA_ROOT / "prefilter"
OPENING5_DIR = DATA_ROOT / "opening5"
MINUTE_DIR = DATA_ROOT / "minute"

BARS_BATCH = 200          # symbols per bars request
CANDIDATE_TOP_N = 40      # top candidates for intraday bars (more than 20 for variant coverage)
RVOL_LOOKBACK = 14        # sessions for RVOL baseline
ATR_BARS = 30             # bars passed to atr14 (spec: always 30, min 15)
MIN_ATR_BARS = 15         # minimum bars to compute ATR
PREFILTER_ADV_MIN = 1_000_000
PREFILTER_ATR_MIN = Decimal("0.50")
PREFILTER_PRICE_MIN = Decimal("4.00")

VALID_EXCHANGES = {"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS"}

ETF_KEYWORDS = ("ETF", "Trust", "Fund", "iShares", "SPDR", "ProShares", "ETN")

# ---------------------------------------------------------------------------
# Asset helpers
# ---------------------------------------------------------------------------


def _is_etf(name: str) -> bool:
    return any(kw in name for kw in ETF_KEYWORDS)


def _symbol_ok(symbol: str) -> bool:
    return "." not in symbol and "/" not in symbol


# ---------------------------------------------------------------------------
# ATR / prefilter helpers
# ---------------------------------------------------------------------------


@dataclass
class _Bar:
    """Thin wrapper so the production atr14 function can consume daily bar rows."""

    high: Decimal
    low: Decimal
    close: Decimal


def _bars_to_objs(rows: list[dict]) -> list[_Bar]:  # type: ignore[type-arg]
    out = []
    for r in rows:
        try:
            out.append(_Bar(
                high=Decimal(str(r["high"])),
                low=Decimal(str(r["low"])),
                close=Decimal(str(r["close"])),
            ))
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            # unparseable bar: dropped (the caller requires MIN_ATR_BARS usable bars)
            logger.debug("prefilter: dropping unparseable daily bar %r: %s", r, exc)
    return out


def _compute_prefilter_row(
    sym: str,
    session_date: date,
    bars_before: list[dict],  # type: ignore[type-arg]
    raw_close_by_date: dict[str, str] | None = None,
) -> dict | None:  # type: ignore[type-arg]
    """Return a prefilter row for (sym, session_date) or None if insufficient data.

    Uses only bars with date < session_date (no look-ahead).
    Passes exactly the last 30 bars (or fewer, min 15) to atr14.
    The $5 price floor uses the UNADJUSTED prior close when ``raw_close_by_date`` has
    it (split-adjusted history would let a later reverse split lift a sub-$5 name
    over the floor); otherwise it falls back to the adjusted close.
    """
    # Deferred import — no DB / network at module import time
    from app.research.alt_orb import atr14  # noqa: PLC0415

    if len(bars_before) < MIN_ATR_BARS:
        return None

    tail = bars_before[-ATR_BARS:]  # last 30 bars
    bar_objs = _bars_to_objs(tail)
    if len(bar_objs) < MIN_ATR_BARS:
        return None

    try:
        atr_val = atr14(bar_objs)
    except (ValueError, TypeError, ArithmeticError) as exc:
        logger.debug("prefilter %s %s: no atr14: %s", sym, session_date, exc)
        return None

    adv_tail = bars_before[-14:]
    try:
        adv = sum(int(r.get("volume", 0) or 0) for r in adv_tail) / len(adv_tail)
    except (ValueError, TypeError, AttributeError, OverflowError) as exc:
        logger.debug("prefilter %s %s: no adv14: %s", sym, session_date, exc)
        return None

    prior_close = Decimal(str(bars_before[-1]["close"]))
    prior_close_raw: Decimal | None = None
    raw_val = (raw_close_by_date or {}).get(str(bars_before[-1].get("date", ""))[:10])
    if raw_val not in (None, ""):
        try:
            prior_close_raw = Decimal(str(raw_val))
        except ArithmeticError as exc:  # decimal.InvalidOperation: unparseable raw close
            logger.debug("prefilter %s %s: raw close %r unusable: %s", sym, session_date,
                         raw_val, exc)
            prior_close_raw = None

    # Apply pre-filter thresholds
    if len(bars_before) < MIN_ATR_BARS:
        return None
    if adv < PREFILTER_ADV_MIN:
        return None
    if atr_val <= PREFILTER_ATR_MIN:
        return None
    floor_price = prior_close_raw if prior_close_raw is not None else prior_close
    if floor_price <= PREFILTER_PRICE_MIN:
        return None

    return {
        "date": session_date.isoformat(),
        "symbol": sym,
        "atr14": str(atr_val),
        "adv14": str(adv),
        "prior_close": str(prior_close),
        # "" when unknown (no daily_raw download) → consumers fall back to prior_close
        "prior_close_raw": str(prior_close_raw) if prior_close_raw is not None else "",
    }


# ---------------------------------------------------------------------------
# Step 1: Assets
# ---------------------------------------------------------------------------


def download_assets(client: AlpacaClient, manifest: Manifest, force: bool = False) -> None:
    """Download active + inactive us_equity assets and save to assets.parquet."""
    key = "assets"
    if not force and manifest.is_complete("assets", key):
        logger.info("assets: already complete, skipping")
        return

    logger.info("assets: downloading active assets")
    active = client.get_assets(status="active", asset_class="us_equity")
    logger.info("assets: downloading inactive assets")
    inactive = client.get_assets(status="inactive", asset_class="us_equity")

    rows = []
    seen: set[str] = set()
    for a in active + inactive:
        sym = a.get("symbol", "")
        if not sym or sym in seen:
            continue
        if not _symbol_ok(sym):
            continue
        exchange = a.get("exchange", "")
        if exchange not in VALID_EXCHANGES:
            continue
        seen.add(sym)
        rows.append({
            "symbol": sym,
            "asset_id": a.get("id", ""),
            "name": a.get("name", ""),
            "exchange": exchange,
            "status": a.get("status", ""),
            "is_etf": _is_etf(a.get("name", "")),
        })

    df = pd.DataFrame(rows)
    write_parquet(df, ASSETS_PATH)
    manifest.mark_complete("assets", key, requests=2)
    logger.info("assets: saved %d symbols to %s", len(df), ASSETS_PATH)


# ---------------------------------------------------------------------------
# Step 2: Daily bars
# ---------------------------------------------------------------------------


def download_daily(
    client: AlpacaClient,
    manifest: Manifest,
    start: date = DAILY_START,
    end: date | None = None,
    feed: str = "sip",
    force: bool = False,
    adjustment: str = "split",
) -> None:
    """Download daily bars in annual chunks.

    ``adjustment="split"`` (default) → daily/ (ATR, ADV, ratios). ``"raw"`` → daily_raw/
    with symbol/date/close only: the unadjusted prior close for absolute price
    thresholds, so a later reverse split cannot lift a sub-$5 name over the floor.
    """
    raw = adjustment == "raw"
    dataset = "daily_raw" if raw else "daily"
    out_dir = DAILY_RAW_DIR if raw else DAILY_DIR
    if end is None:
        end = date.today() - timedelta(days=1)

    if not ASSETS_PATH.exists():
        raise RuntimeError("Run download_assets first — assets.parquet not found")

    assets_df = read_parquet(ASSETS_PATH)
    listed = list(assets_df["symbol"].unique())
    all_symbols = requestable_symbols(listed)
    if len(all_symbols) < len(listed):
        logger.info("%s: skipping %d non-requestable symbols (CUSIP-like, lower-case, "
                    "_DELISTED placeholders)", dataset, len(listed) - len(all_symbols))

    for year in range(start.year, end.year + 1):
        yr_str = str(year)
        if not force and manifest.is_complete(dataset, yr_str):
            logger.info("%s %s: already complete, skipping", dataset, yr_str)
            continue

        yr_start = max(start, date(year, 1, 1))
        yr_end = min(end, date(year, 12, 31))
        logger.info(
            "daily %s: fetching %d symbols from %s to %s",
            yr_str, len(all_symbols), yr_start, yr_end,
        )

        all_rows: list[dict] = []  # type: ignore[type-arg]
        req_count = 0
        failed_batches = 0
        for i in range(0, len(all_symbols), BARS_BATCH):
            batch = all_symbols[i : i + BARS_BATCH]
            try:
                reqs = [0]
                bars = get_bars_resilient(
                    client,
                    batch,
                    reqs,
                    start=yr_start.isoformat(),
                    end=yr_end.isoformat(),
                    timeframe="1Day",
                    feed=feed,
                    adjustment=adjustment,
                    limit=10000,
                )
                req_count += reqs[0]
                for sym, sym_bars in bars.items():
                    for b in sym_bars:
                        if raw:
                            all_rows.append({"symbol": sym, "date": b["t"][:10],
                                             "close": str(b.get("c", ""))})
                            continue
                        all_rows.append({
                            "symbol": sym,
                            "date": b["t"][:10],  # ISO date string
                            "open": str(b.get("o", "")),
                            "high": str(b.get("h", "")),
                            "low": str(b.get("l", "")),
                            "close": str(b.get("c", "")),
                            "volume": int(b.get("v", 0) or 0),
                            "vwap": str(b.get("vw", "")),
                            "trade_count": int(b.get("n", 0) or 0),
                        })
            except Exception as exc:
                # batch fetch or parse failed: counted (year not marked complete, retried)
                failed_batches += 1
                logger.warning("%s %s: batch %d failed: %s", dataset, yr_str, i, exc,
                               exc_info=True)

        if all_rows:
            df = pd.DataFrame(all_rows)
            path = out_dir / f"{yr_str}.parquet"
            write_parquet(df, path)
            logger.info("%s %s: saved %d bars", dataset, yr_str, len(df))

        if failed_batches:
            logger.error("%s %s: %d batch(es) failed — NOT marked complete; re-run to retry",
                         dataset, yr_str, failed_batches)
            continue
        manifest.mark_complete(dataset, yr_str, requests=req_count)


# ---------------------------------------------------------------------------
# Step 2b: regime daily closes (SPY / VIXY history for the point-in-time SMA200)
# ---------------------------------------------------------------------------
#
# The daily cache starts at DAILY_START (2015-10-01), so SPY's 200-session mean (the live
# bear-regime rule, backtest/live_entry.spy_regime) would be undefined for most of 2016.
# This small, separate cache holds just the regime symbols from REGIME_DAILY_START; the
# engine merges it with daily/ (backtest/engine._daily_closes).

REGIME_DAILY_START = date(2014, 6, 1)
REGIME_SYMBOLS: tuple[str, ...] = ("SPY", "VIXY")
REGIME_DAILY_DIR = DATA_ROOT / "daily_regime"


def yahoo_daily_closes(symbol: str, start: date, end: date,
                       get: Callable[..., Any] | None = None) -> list[tuple[str, float]]:
    """[(YYYY-MM-DD, close)] from Yahoo's public chart API (split-adjusted ``close``;
    ``adjclose`` — dividend-adjusted — is deliberately not used)."""
    import httpx  # noqa: PLC0415

    p1 = int(datetime(start.year, start.month, start.day, tzinfo=ZoneInfo("UTC")).timestamp())
    p2 = int(datetime(end.year, end.month, end.day, tzinfo=ZoneInfo("UTC")).timestamp())
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    params: dict[str, str | int] = {"period1": p1, "period2": p2, "interval": "1d", "events": "split"}
    if get is None:
        resp = httpx.get(url, params=params, timeout=30.0,
                         headers={"User-Agent": "Mozilla/5.0 (backtest research)"})
        resp.raise_for_status()
        data = resp.json()
    else:
        data = get(url, params)
    res = (data.get("chart") or {}).get("result") or []
    if not res:
        raise ValueError(f"yahoo chart: no result for {symbol}")
    ts = res[0].get("timestamp") or []
    closes = ((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    ny = ZoneInfo("America/New_York")
    out = [(datetime.fromtimestamp(t, tz=ny).date().isoformat(), float(c))
           for t, c in zip(ts, closes, strict=False) if c is not None]
    if not out:
        raise ValueError(f"yahoo chart: no closes for {symbol}")
    return out


def download_regime_daily(
    client: AlpacaClient, manifest: Manifest, start: date = REGIME_DAILY_START,
    end: date | None = None, feed: str = "sip", force: bool = False,
) -> None:
    """SPY / VIXY split-adjusted daily closes → daily_regime/<SYMBOL>.parquet."""
    if end is None:
        end = date.today() - timedelta(days=1)
    if not force and manifest.is_complete("daily_regime", f"{start}..{end}"):
        logger.info("daily_regime %s..%s: already complete, skipping", start, end)
        return
    reqs = [0]
    bars = get_bars_resilient(client, list(REGIME_SYMBOLS), reqs, start=start.isoformat(),
                              end=end.isoformat(), timeframe="1Day", feed=feed,
                              adjustment="split", limit=10000)
    missing = [s for s in REGIME_SYMBOLS if not bars.get(s)]
    for sym in REGIME_SYMBOLS:
        rows = [{"symbol": sym, "date": b["t"][:10], "close": float(b["c"]), "source": "alpaca"}
                for b in bars.get(sym) or [] if b.get("c") is not None]
        if sym == "SPY" and rows and rows[0]["date"] > start.isoformat():
            # Alpaca SIP history starts 2016-01-04: fill SPY's earlier closes (the SMA200
            # look-back) from Yahoo's public daily chart (split-adjusted close, like ours).
            try:
                early = yahoo_daily_closes(sym, start, date.fromisoformat(rows[0]["date"]))
                rows = [{"symbol": sym, "date": d, "close": c, "source": "yahoo"}
                        for d, c in early if d < rows[0]["date"]] + rows
            except Exception as exc:  # noqa: BLE001 — the Alpaca part is still useful
                logger.warning("daily_regime %s: pre-%s history unavailable: %s", sym,
                               rows[0]["date"], exc)
        if rows:
            write_parquet(pd.DataFrame(rows), REGIME_DAILY_DIR / f"{sym}.parquet")
            logger.info("daily_regime %s: saved %d closes %s..%s", sym, len(rows),
                        rows[0]["date"], rows[-1]["date"])
    if missing:
        logger.error("daily_regime: no bars for %s — NOT marked complete", missing)
        return
    manifest.mark_complete("daily_regime", f"{start}..{end}", requests=reqs[0])


# ---------------------------------------------------------------------------
# Step 3: Prefilter
# ---------------------------------------------------------------------------


def _load_daily_by_symbol(years_needed: set[int]) -> dict[str, list[dict]]:  # type: ignore[type-arg]
    """All cached daily bars for ``years_needed``, grouped by symbol, sorted by date."""
    all_daily: dict[str, list[dict]] = {}  # type: ignore[type-arg]
    for yr in years_needed:
        path = DAILY_DIR / f"{yr}.parquet"
        if path.exists():
            df = read_parquet(path)
            for _, row in df.iterrows():
                sym = row["symbol"]
                all_daily.setdefault(sym, []).append(row.to_dict())

    # Sort each symbol's bars by date
    for sym in all_daily:
        all_daily[sym].sort(key=lambda r: r["date"])
    return all_daily


def _load_raw_closes(years_needed: set[int]) -> dict[str, dict[str, str]]:
    """Unadjusted closes symbol -> date -> close (optional: absent → adjusted fallback,
    logged once)."""
    raw_closes: dict[str, dict[str, str]] = {}
    for yr in years_needed:
        path = DAILY_RAW_DIR / f"{yr}.parquet"
        if path.exists():
            rdf = read_parquet(path)
            for sym_r, d_r, c_r in zip(rdf["symbol"], rdf["date"], rdf["close"], strict=True):
                raw_closes.setdefault(str(sym_r), {})[str(d_r)[:10]] = str(c_r)
    if not raw_closes:
        logger.warning("prefilter: no daily_raw data — price floor uses split-adjusted closes "
                       "(look-ahead from future splits); run the download to fetch raw closes")
    return raw_closes


def _prefilter_rows_for_day(
    d: date,
    all_daily: dict[str, list[dict]],  # type: ignore[type-arg]
    dates_by_sym: dict[str, list[str]],
    raw_closes: dict[str, dict[str, str]],
) -> list[dict]:  # type: ignore[type-arg]
    d_iso = d.isoformat()
    rows: list[dict] = []  # type: ignore[type-arg]
    for sym, bars in all_daily.items():
        # Only bars strictly before d. _compute_prefilter_row reads at most the last
        # ATR_BARS of them (len check needs >= MIN_ATR_BARS), so pass just that tail.
        i = bisect.bisect_left(dates_by_sym[sym], d_iso)
        if i < MIN_ATR_BARS:
            continue
        bars_before = bars[i - ATR_BARS if i > ATR_BARS else 0 : i]
        row = _compute_prefilter_row(sym, d, bars_before, raw_closes.get(sym))
        if row is not None:
            rows.append(row)
    return rows


def _write_prefilter_rows(rows_by_year: dict[int, list[dict]]) -> None:  # type: ignore[type-arg]
    for yr, rows in rows_by_year.items():
        path = PREFILTER_DIR / f"{yr}.parquet"
        # Merge with existing if present
        if path.exists():
            existing = read_parquet(path)
            new_df = pd.DataFrame(rows)
            combined = pd.concat([existing, new_df], ignore_index=True)
            # keep="last": a --force recompute replaces stale rows
            combined = combined.drop_duplicates(subset=["date", "symbol"], keep="last")
            write_parquet(combined, path)
        else:
            write_parquet(pd.DataFrame(rows), path)
        logger.info("prefilter %d: saved %d rows", yr, len(rows))


def download_prefilter(
    manifest: Manifest,
    start: date,
    end: date,
    force: bool = False,
) -> None:
    """Compute atr14/adv14/prior_close for each trading day using daily bars.

    No network calls — reads from the daily cache.
    Uses only bars dated < d (no look-ahead).
    """
    days = trading_days(start, end)
    if not days:
        return

    years_needed = set(range(start.year - 1, end.year + 1))  # -1 for ATR history
    all_daily = _load_daily_by_symbol(years_needed)
    raw_closes = _load_raw_closes(years_needed)

    rows_by_year: dict[int, list[dict]] = {}  # type: ignore[type-arg]
    # Sorted date keys per symbol: bisect finds "bars strictly before d" in O(log n)
    # instead of rescanning the whole history for every (day, symbol) — the old scan
    # was O(days × symbols × bars) (~10 h for 2016-2023).
    dates_by_sym = {sym: [str(b.get("date", "")) for b in bars] for sym, bars in all_daily.items()}

    for d in days:
        if not force and manifest.is_complete("prefilter", d.isoformat()):
            continue
        day_rows = _prefilter_rows_for_day(d, all_daily, dates_by_sym, raw_closes)
        if day_rows:
            rows_by_year.setdefault(d.year, []).extend(day_rows)
        manifest.mark_complete("prefilter", d.isoformat())

    _write_prefilter_rows(rows_by_year)


# ---------------------------------------------------------------------------
# Step 4: Opening 5-minute bars
# ---------------------------------------------------------------------------


def download_opening5(
    client: AlpacaClient,
    manifest: Manifest,
    start: date,
    end: date,
    feed: str = "sip",
    force: bool = False,
) -> None:
    """Download 09:30-09:34 5-min bars for pre-filter symbols on each trading day."""
    days = trading_days(start, end)

    for d in days:
        d_iso = d.isoformat()
        if not force and manifest.is_complete("opening5", d_iso):
            continue

        # Load pre-filter symbols for this day
        prefilter_path = PREFILTER_DIR / f"{d.year}.parquet"
        if not prefilter_path.exists():
            logger.debug("opening5 %s: no prefilter data, skipping", d_iso)
            continue

        pf_df = read_parquet(prefilter_path)
        day_syms = list(pf_df[pf_df["date"] == d_iso]["symbol"].unique())
        if not day_syms:
            manifest.mark_complete("opening5", d_iso, requests=0)
            continue

        # Window: 09:30:00 ET to 09:34:59 ET
        bar_start = datetime(d.year, d.month, d.day, 9, 30, 0, tzinfo=ET).isoformat()
        bar_end = datetime(d.year, d.month, d.day, 9, 34, 59, tzinfo=ET).isoformat()

        rows: list[dict] = []  # type: ignore[type-arg]
        req_count = 0
        failed_batches = 0
        for i in range(0, len(day_syms), BARS_BATCH):
            batch = day_syms[i : i + BARS_BATCH]
            try:
                bars = client.get_bars(
                    batch,
                    start=bar_start,
                    end=bar_end,
                    timeframe="5Min",
                    feed=feed,
                    adjustment="split",
                    limit=10000,
                )
                req_count += 1
                for sym in batch:
                    sym_bars = bars.get(sym, [])
                    if sym_bars:
                        b = sym_bars[0]
                        rows.append({
                            "date": d_iso,
                            "symbol": sym,
                            "open": str(b.get("o", "")),
                            "high": str(b.get("h", "")),
                            "low": str(b.get("l", "")),
                            "close": str(b.get("c", "")),
                            "volume": int(b.get("v", 0) or 0),
                        })
                    # else: no bar = no trades in window; don't store (spec §3.5)
            except Exception as exc:
                # counted: the day is not marked complete, so the next run retries it
                failed_batches += 1
                logger.warning("opening5 %s: batch %d failed: %s", d_iso, i, exc,
                               exc_info=True)

        if rows:
            df = pd.DataFrame(rows)
            path = OPENING5_DIR / f"{d.year}.parquet"
            if path.exists():
                existing = read_parquet(path)
                combined = pd.concat([existing, df], ignore_index=True)
                # keep="last": a --force recompute replaces stale rows
                combined = combined.drop_duplicates(subset=["date", "symbol"], keep="last")
                write_parquet(combined, path)
            else:
                write_parquet(df, path)

        if failed_batches:
            logger.error("opening5 %s: %d batch(es) failed — NOT marked complete; re-run to retry",
                         d_iso, failed_batches)
            continue
        manifest.mark_complete("opening5", d_iso, requests=req_count)
        logger.info("opening5 %s: %d symbols", d_iso, len(rows))


# ---------------------------------------------------------------------------
# RVOL ranking helper (for identifying top-N candidates for minute bars)
# ---------------------------------------------------------------------------


def _rank_candidates(d: date, top_n: int = CANDIDATE_TOP_N) -> list[str]:
    """Return top-N symbols by RVOL on date d using the opening5 cache.

    Uses only the previous RVOL_LOOKBACK sessions for the baseline (no look-ahead).
    Returns symbols for which we have both prefilter data and an opening5 bar.
    """
    from app.research.alt_orb import rvol as compute_rvol  # noqa: PLC0415

    d_iso = d.isoformat()

    pf_path = PREFILTER_DIR / f"{d.year}.parquet"
    op5_path = OPENING5_DIR / f"{d.year}.parquet"
    if not pf_path.exists() or not op5_path.exists():
        return []

    pf_df = read_parquet(pf_path)

    day_syms = set(pf_df[pf_df["date"] == d_iso]["symbol"].unique())
    if not day_syms:
        return []

    # Load opening5 for baseline (prior 14 sessions + today)
    # We need opening5 from multiple years potentially
    all_op5_dfs = []
    for yr in range(d.year - 1, d.year + 1):
        p = OPENING5_DIR / f"{yr}.parquet"
        if p.exists():
            all_op5_dfs.append(read_parquet(p))
    if not all_op5_dfs:
        return []
    all_op5 = pd.concat(all_op5_dfs, ignore_index=True)

    # Get today's opening5 volumes
    today_op5 = all_op5[all_op5["date"] == d_iso].set_index("symbol")["volume"].to_dict()

    # Get previous 14 sessions' opening5 for baseline
    days_before = trading_days(
        date.fromordinal(d.toordinal() - 30), date.fromordinal(d.toordinal() - 1)
    )
    baseline_days = [dd.isoformat() for dd in days_before[-RVOL_LOOKBACK:]]
    baseline_df = all_op5[all_op5["date"].isin(baseline_days)]

    scored: list[tuple[float, str]] = []
    for sym in day_syms:
        or_vol = int(today_op5.get(sym, 0))
        sym_baseline = baseline_df[baseline_df["symbol"] == sym]["volume"].tolist()
        sym_baseline_int: list[int | None] = [int(v) for v in sym_baseline]
        if len(sym_baseline_int) != RVOL_LOOKBACK:
            continue
        # rvol returns None if baseline is None/empty or any session missing
        rv = compute_rvol(or_vol, sym_baseline_int)
        if rv is not None and float(rv) >= 1.0:
            scored.append((float(rv), sym))

    scored.sort(key=lambda x: (-x[0], x[1]))  # desc RVOL, then symbol asc for determinism
    return [sym for _, sym in scored[:top_n]]


# ---------------------------------------------------------------------------
# Step 5: Intraday 1-minute bars
# ---------------------------------------------------------------------------


def download_minute(
    client: AlpacaClient,
    manifest: Manifest,
    start: date,
    end: date,
    feed: str = "sip",
    force: bool = False,
) -> None:
    """Download 1-min intraday bars for top-40 candidates + SPY + QQQ per day."""
    days = trading_days(start, end)

    for d in days:
        d_iso = d.isoformat()
        if not force and manifest.is_complete("minute", d_iso):
            continue

        candidates = _rank_candidates(d)
        symbols = list(dict.fromkeys(["SPY", "QQQ"] + candidates))  # SPY/QQQ always first

        bar_start = datetime(d.year, d.month, d.day, 9, 30, 0, tzinfo=ET).isoformat()
        bar_end = datetime(d.year, d.month, d.day, 16, 0, 0, tzinfo=ET).isoformat()

        rows: list[dict] = []  # type: ignore[type-arg]
        req_count = 0
        failed_batches = 0
        for i in range(0, len(symbols), BARS_BATCH):
            batch = symbols[i : i + BARS_BATCH]
            try:
                bars = client.get_bars(
                    batch,
                    start=bar_start,
                    end=bar_end,
                    timeframe="1Min",
                    feed=feed,
                    adjustment="split",
                    limit=10000,
                )
                req_count += 1
                for sym, sym_bars in bars.items():
                    for b in sym_bars:
                        rows.append({
                            "symbol": sym,
                            "ts": b["t"],  # UTC ISO string
                            "open": str(b.get("o", "")),
                            "high": str(b.get("h", "")),
                            "low": str(b.get("l", "")),
                            "close": str(b.get("c", "")),
                            "volume": int(b.get("v", 0) or 0),
                            "trade_count": int(b.get("n", 0) or 0),
                            "vwap": str(b.get("vw", "")),
                        })
            except Exception as exc:
                # batch fetch or parse failed: counted (day not marked complete, retried)
                failed_batches += 1
                logger.warning("minute %s: batch %d failed: %s", d_iso, i, exc,
                               exc_info=True)

        if rows:
            path = MINUTE_DIR / str(d.year) / f"{d_iso}.parquet"
            write_parquet(pd.DataFrame(rows), path)

        if failed_batches:
            logger.error("minute %s: %d batch(es) failed — NOT marked complete; re-run to retry",
                         d_iso, failed_batches)
            continue
        manifest.mark_complete("minute", d_iso, requests=req_count)
        logger.info("minute %s: %d symbols, %d bars", d_iso, len(symbols), len(rows))


# ---------------------------------------------------------------------------
# Step 6 (variants): premarket bars + intraday bars for non-RVOL universes
# ---------------------------------------------------------------------------

PREMARKET_DIR = DATA_ROOT / "premarket"
PREMARKET_BATCH = 100  # 5-min bars 04:00-09:20 ≤ 65 × 100 symbols < one 10k page


def download_premarket(
    client: AlpacaClient,
    manifest: Manifest,
    start: date,
    end: date,
    feed: str = "sip",
    force: bool = False,
) -> None:
    """Point-in-time premarket summary per (day, prefilter symbol).

    Fetches 5-minute bars 04:00-09:20 ET (the 09:20 bar closes at 09:25 = the worker's
    universe freeze) and stores pm_last / pm_volume / pm_bars in premarket/{year}.parquet.
    About ceil(N/100) requests per day (N ≈ prefilter symbols): ~20 per day for N=2,000,
    or ~5,000 per year (~28 min at 180 req/min).
    """
    from backtest.features import summarize_premarket_bars  # noqa: PLC0415

    for d in trading_days(start, end):
        d_iso = d.isoformat()
        if not force and manifest.is_complete("premarket", d_iso):
            continue
        pf_path = PREFILTER_DIR / f"{d.year}.parquet"
        if not pf_path.exists():
            continue
        pf = read_parquet(pf_path)
        syms = sorted(set(pf[pf["date"] == d_iso]["symbol"].astype(str)))
        bar_start = datetime(d.year, d.month, d.day, 4, 0, tzinfo=ET).isoformat()
        bar_end = datetime(d.year, d.month, d.day, 9, 20, tzinfo=ET).isoformat()
        rows: list[dict] = []  # type: ignore[type-arg]
        req = 0
        failed_batches = 0
        for i in range(0, len(syms), PREMARKET_BATCH):
            batch = syms[i : i + PREMARKET_BATCH]
            try:
                bars = client.get_bars(batch, start=bar_start, end=bar_end, timeframe="5Min",
                                       feed=feed, adjustment="split", limit=10000)
                req += 1
            except Exception as exc:  # noqa: BLE001 — per-batch fetch, counted and retried on the next run
                failed_batches += 1
                logger.warning("premarket %s: batch %d failed: %s", d_iso, i, exc)
                continue
            for sym, sym_bars in bars.items():
                summary = summarize_premarket_bars(sym_bars, d)
                if summary is not None:
                    rows.append({"date": d_iso, "symbol": sym, **summary})
        if rows:
            path = PREMARKET_DIR / f"{d.year}.parquet"
            new_df = pd.DataFrame(rows)
            if path.exists():
                new_df = pd.concat([read_parquet(path), new_df], ignore_index=True)
                new_df = new_df.drop_duplicates(subset=["date", "symbol"], keep="last")
            write_parquet(new_df, path)
        if failed_batches:
            # Partial data is kept (rows above), but the day stays incomplete so the next
            # run retries it — otherwise missing symbols silently read as "no gap".
            logger.error(
                "premarket %s: %d batch(es) failed — day NOT marked complete; re-run to retry",
                d_iso, failed_batches,
            )
            continue
        manifest.mark_complete("premarket", d_iso, requests=req)
        logger.info("premarket %s: %d/%d symbols with bars", d_iso, len(rows), len(syms))


def download_minute_extra(
    client: AlpacaClient,
    start: date,
    end: date,
    symbols_for_day: Callable[[date], list[str]],
    feed: str = "sip",
    manifest: Manifest | None = None,
) -> int:
    """Add 1-min bars for symbols a variant selects but the RVOL top-40 cache lacks.

    ``symbols_for_day(d)`` returns the symbols needed on d (e.g. the reconstructed
    worker premarket universe). Only missing symbols are fetched; rows are merged into
    minute/{year}/{date}.parquet. Every rewritten day is recorded in the manifest under
    ``minute_extra`` (the manifest is part of the experiment runner's data digest).
    Returns the request count.
    """
    if manifest is None:
        manifest = Manifest(DATA_ROOT / "manifest.json")
    total_req = 0
    for d in trading_days(start, end):
        d_iso = d.isoformat()
        path = MINUTE_DIR / str(d.year) / f"{d_iso}.parquet"
        existing = read_parquet(path) if path.exists() else None
        have = set(existing["symbol"].astype(str)) if existing is not None else set()
        need = sorted(set(symbols_for_day(d)) - have)
        if not need:
            continue
        bar_start = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET).isoformat()
        bar_end = datetime(d.year, d.month, d.day, 16, 0, tzinfo=ET).isoformat()
        rows: list[dict] = []  # type: ignore[type-arg]
        day_req = 0
        for i in range(0, len(need), BARS_BATCH):
            try:
                bars = client.get_bars(need[i : i + BARS_BATCH], start=bar_start, end=bar_end,
                                       timeframe="1Min", feed=feed, adjustment="split",
                                       limit=10000)
                total_req += 1
                day_req += 1
            except Exception as exc:  # noqa: BLE001 — per-batch fetch; missing symbols are re-requested next run
                logger.warning("minute-extra %s: batch %d failed: %s", d_iso, i, exc)
                continue
            for sym, sym_bars in bars.items():
                for b in sym_bars:
                    rows.append({
                        "symbol": sym, "ts": b["t"], "open": str(b.get("o", "")),
                        "high": str(b.get("h", "")), "low": str(b.get("l", "")),
                        "close": str(b.get("c", "")), "volume": int(b.get("v", 0) or 0),
                        "trade_count": int(b.get("n", 0) or 0), "vwap": str(b.get("vw", "")),
                    })
        if rows:
            df = pd.DataFrame(rows)
            if existing is not None:
                df = pd.concat([existing, df], ignore_index=True)
            write_parquet(df, path)
            manifest.mark_complete("minute_extra", d_iso, requests=day_req, extra={
                "symbols_added": sorted({str(r["symbol"]) for r in rows}),
                "rows": len(df)})
        logger.info("minute-extra %s: +%d symbols", d_iso, len(need))
    return total_req


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def run_download(
    start: date,
    end: date,
    feed: str = "sip",
    force: bool = False,
    client: AlpacaClient | None = None,
    refresh_prefilter: bool = False,
) -> Manifest:
    """Run the full stage-1 download pipeline.

    Caller is responsible for providing an ``AlpacaClient`` with valid credentials.
    If ``client`` is None, a new one is created from environment variables.
    """
    own_client = client is None
    _client: AlpacaClient = client if client is not None else AlpacaClient()

    manifest = Manifest()

    try:
        download_assets(_client, manifest, force=force)
        download_daily(_client, manifest, start=DAILY_START, end=end, feed=feed, force=force)
        download_daily(_client, manifest, start=DAILY_START, end=end, feed=feed, force=force,
                       adjustment="raw")
        download_regime_daily(_client, manifest, end=end, feed=feed, force=force)
        download_prefilter(manifest, start=start, end=end, force=force or refresh_prefilter)
        download_opening5(_client, manifest, start=start, end=end, feed=feed, force=force)
        download_minute(_client, manifest, start=start, end=end, feed=feed, force=force)
    finally:
        if own_client:
            _client.close()

    return manifest
