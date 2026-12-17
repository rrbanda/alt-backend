"""Forward-confirmation bar cache (contract v1.7) — separate from backtest_data/.

A forward run re-tests a merged promotion on the sessions the live paper worker traded
since the merge. Those sessions are newer than the research cache, so their bars are
downloaded into their own root, ``FORWARD_DATA_DIR`` (default
``~/.altoguarda/forward_data/``), with the SAME downloader code paths
(``backtest.download``) and therefore the same layout, manifest and point-in-time
candidate logic (prefilter from bars dated < d, opening-5 RVOL over the 14 previous
sessions, minute bars for the RVOL top-40 + SPY/QQQ).

Isolation: ``backtest.download`` / ``backtest.cache`` bind their paths to
``BACKTEST_DATA_DIR`` at import time, so the download (``backtest.cli forward-download``)
and the forward arms (``backtest.cli experiment-arm``) run in child processes whose
``BACKTEST_DATA_DIR`` is the forward root; ``download_forward`` refuses to run unless the
imported downloader really points there, and ``ensure_separate`` refuses a forward root
equal to, inside or containing the research cache. This module never writes
backtest_data/.

Append-only: per-day datasets (prefilter, opening5, minute) are only added — a day that
is complete in the forward manifest is never rewritten. Daily bars are re-fetched for the
history range each time (split adjustment is restated retroactively, and the prefilter of
a new day must see consistently adjusted history) and MERGED into the year files (rows are
added or refreshed, never dropped); the manifest records each year's fetched range.

No trading API: the asset list is not fetched (Alpaca's assets endpoint lives on the
trading host). The forward root is seeded once with a read-only copy of the research
cache's ``assets.parquet``; symbols listed after that snapshot are absent (a documented
caveat, reported in the result notes). The client passed to the downloader only exposes
``get_bars`` (market-data host).

``data_digest`` of the forward root (``backtest.engine_digest.data_digest``: manifest
bytes + per-file fingerprint) feeds the engine digest of the forward arms exactly like the
research cache does for primaries.
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

FORWARD_DATA_ENV = "FORWARD_DATA_DIR"
# The engine's SPY SMA200 regime reads ~310 calendar days of daily closes before the
# window (engine._daily_closes); ATR14/ADV14 need 30 bars. 400 days covers both.
HISTORY_CALENDAR_DAYS = 400
# build_candidates needs opening-5 bars (and prefilter rows) for the 14 previous sessions
LOOKBACK_SESSIONS = 15


class ForwardDataError(Exception):
    """The forward bar cache could not be prepared (fail closed: no forward result)."""


def default_forward_dir() -> Path:
    raw = os.environ.get(FORWARD_DATA_ENV, "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".altoguarda" / "forward_data"


def ensure_separate(forward_root: Path, research_root: Path) -> None:
    """Refuse a forward root that is, contains or lies inside the research cache."""
    f, r = forward_root.expanduser().resolve(), research_root.expanduser().resolve()
    if f == r or r in f.parents or f in r.parents:
        raise ForwardDataError(f"FORWARD_DATA_DIR {f} overlaps the research cache {r}; "
                               "forward bars must live in their own directory")
    if f.name == "backtest_data":
        raise ForwardDataError(f"FORWARD_DATA_DIR {f} looks like a research cache")


@dataclass(frozen=True)
class ForwardPlan:
    start: date            # first forward session
    end: date              # last forward session
    lookback_start: date   # prefilter / opening5 from here (RVOL baseline)
    daily_from: date       # daily bars from here (SMA200 + ATR history)


def plan(start: date, end: date) -> ForwardPlan:
    from backtest.calendar import trading_days  # noqa: PLC0415
    if end < start:
        raise ForwardDataError(f"forward window end {end} before start {start}")
    before = trading_days(start - timedelta(days=40), start - timedelta(days=1))
    if len(before) < LOOKBACK_SESSIONS:
        raise ForwardDataError("calendar has too few sessions before the forward window")
    return ForwardPlan(start=start, end=end, lookback_start=before[-LOOKBACK_SESSIONS],
                       daily_from=start - timedelta(days=HISTORY_CALENDAR_DAYS))


class MarketDataOnly:
    """Exposes only ``get_bars`` (data.alpaca.markets) of an AlpacaClient — any other
    attribute (``get_assets`` on the trading host, …) raises."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def get_bars(self, *args: Any, **kwargs: Any) -> Any:
        return self._client.get_bars(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        raise ForwardDataError(f"forward downloads use market data only; {name} refused")


def seed_assets(forward_root: Path, research_root: Path | None) -> bool:
    """Copy (read-only source) the research cache's asset list; re-copy whenever the
    source's content changes (size + sha256 recorded next to the copy). True if present."""
    import hashlib  # noqa: PLC0415
    dst = forward_root / "assets.parquet"
    stamp = forward_root / ".assets.source.sha256"
    src = (research_root / "assets.parquet") if research_root is not None else None
    if src is None or not src.is_file():
        return dst.exists()
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    if dst.exists() and stamp.exists() and stamp.read_text().strip() == digest:
        return True
    forward_root.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(".assets.parquet.tmp")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dst)
    stamp.write_text(digest + "\n")
    return True


def _merge_daily(dl: Any, manifest: Any, client: Any, p: ForwardPlan, adjustment: str) -> None:
    """Re-fetch daily bars over [daily_from, end] per year and merge into the year files."""
    import pandas as pd  # noqa: PLC0415

    from backtest.cache import read_parquet, write_parquet  # noqa: PLC0415
    raw = adjustment == "raw"
    dataset = "daily_raw" if raw else "daily"
    out_dir: Path = dl.DAILY_RAW_DIR if raw else dl.DAILY_DIR
    for year in range(p.daily_from.year, p.end.year + 1):
        y0, y1 = max(p.daily_from, date(year, 1, 1)), min(p.end, date(year, 12, 31))
        path = out_dir / f"{year}.parquet"
        old = read_parquet(path) if path.exists() else None
        manifest.clear(dataset, str(year))
        dl.download_daily(client, manifest, start=y0, end=y1, adjustment=adjustment)
        if not manifest.is_complete(dataset, str(year)):
            # keep what we had (download_daily may have written a partial year)
            if old is not None:
                write_parquet(old, path)
            raise ForwardDataError(f"{dataset} {year}: download incomplete")
        new = read_parquet(path) if path.exists() else None
        if old is not None and new is not None:
            merged = pd.concat([old, new], ignore_index=True)
            merged = merged.drop_duplicates(subset=["symbol", "date"], keep="last")
            write_parquet(merged.sort_values(["date", "symbol"], kind="stable"), path)
        elif old is not None:
            write_parquet(old, path)
        manifest.mark_complete(dataset, str(year), extra={
            "fetched_from": y0.isoformat(), "fetched_through": y1.isoformat()})


def download_forward(start: date, end: date, *, client: Any,
                     research_root: Path | None) -> dict[str, Any]:
    """Download / extend the forward cache for [start, end]. Must run in a process whose
    ``BACKTEST_DATA_DIR`` is the forward root (``backtest.cli forward-download``)."""
    from backtest import download as dl  # noqa: PLC0415
    from backtest.cache import DATA_ROOT, Manifest  # noqa: PLC0415
    from backtest.calendar import trading_days  # noqa: PLC0415
    from backtest.engine_digest import data_digest  # noqa: PLC0415

    root = DATA_ROOT.expanduser().resolve()
    env_root = os.environ.get("BACKTEST_DATA_DIR", "")
    if not env_root or Path(env_root).expanduser().resolve() != root \
            or Path(dl.MINUTE_DIR).resolve().parent != root:
        raise ForwardDataError("the downloader is not bound to the forward root "
                               f"(BACKTEST_DATA_DIR={env_root!r}, DATA_ROOT={root})")
    if research_root is not None:
        ensure_separate(root, research_root)
    p = plan(start, end)
    if not seed_assets(root, research_root):
        raise ForwardDataError("no asset list: the forward cache is seeded from the research "
                               "cache's assets.parquet (the trading API is never called)")
    md: Any = MarketDataOnly(client)  # duck-typed AlpacaClient (get_bars only)
    manifest = Manifest(root / "manifest.json")
    if not manifest.is_complete("assets", "assets"):
        manifest.mark_complete("assets", "assets", extra={
            "source": "seeded from the research cache (read-only copy)"})
    _merge_daily(dl, manifest, md, p, "split")
    _merge_daily(dl, manifest, md, p, "raw")
    dl.download_prefilter(manifest, start=p.lookback_start, end=p.end)
    dl.download_opening5(md, manifest, start=p.lookback_start, end=p.end)
    dl.download_minute(md, manifest, start=p.start, end=p.end)
    missing = [f"{ds} {d}" for d in trading_days(p.lookback_start, p.end)
               for ds in ("prefilter", "opening5")
               if not manifest.is_complete(ds, d.isoformat())]
    missing += [f"minute {d}" for d in trading_days(p.start, p.end)
                if not manifest.is_complete("minute", d.isoformat())]
    if missing:
        raise ForwardDataError(f"forward cache incomplete: {missing[:5]}"
                               f"{' …' if len(missing) > 5 else ''}")
    return {"ok": True, "data_root": str(root), "data_digest": data_digest(root),
            "start": p.start.isoformat(), "end": p.end.isoformat(),
            "lookback_start": p.lookback_start.isoformat(),
            "daily_from": p.daily_from.isoformat(),
            "sessions": len(trading_days(p.start, p.end)),
            "requests_total": manifest.total_requests()}
