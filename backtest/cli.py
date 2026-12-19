"""ALT-ORB backtest CLI.

Usage:
    python -m backtest.cli download --start 2016-01-04 --end 2023-02-28
    python -m backtest.cli download --start 2016-01-04 --end 2023-02-28 --force
    python -m backtest.cli download --start 2016-01-04 --end 2023-02-28 --feed iex
    python -m backtest.cli data-report
    python -m backtest.cli run --preset paper --start 2016-01-04 --end 2023-02-28
    python -m backtest.cli sweep-costs --preset paper --start 2016-01-04 --end 2023-02-28
    python -m backtest.cli download-premarket --start 2024-01-02 --end 2024-12-31
    python -m backtest.cli variants --start 2024-01-02 --end 2024-12-31 \
        --variants baseline,worker_current --slippage-per-share 0.01
    python -m backtest.cli experiments --once [--deadline-et 07:00] [--dry-run ...]
    python -m backtest.cli experiments-promote
    python -m backtest.cli drift [--date YYYY-MM-DD] [--out PATH] [--max-minutes 20]
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import sys
from collections.abc import Callable, Iterator
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from backtest.experiment_runner import AltAgiClient, RunnerDeps

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("backtest.cli")

RUNS_DIR = Path(os.environ.get("BACKTEST_RUNS_DIR", "backtest_runs"))


# ---------------------------------------------------------------------------
# Shared arg helpers
# ---------------------------------------------------------------------------


def _parse_date(s: str) -> date:
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(f"Date must be YYYY-MM-DD, got: {s!r}") from None


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_download(args: argparse.Namespace) -> int:
    """Download all stage-1 data."""
    from backtest.alpaca_data import AlpacaClient  # noqa: PLC0415
    from backtest.download import run_download  # noqa: PLC0415

    start: date = args.start
    end: date = args.end
    feed: str = args.feed
    force: bool = args.force

    if start >= end:
        logger.error("--start must be before --end")
        return 1

    logger.info(
        "Starting download: %s → %s, feed=%s, force=%s", start, end, feed, force
    )

    client = AlpacaClient()
    try:
        manifest = run_download(start=start, end=end, feed=feed, force=force, client=client,
                                refresh_prefilter=bool(getattr(args, "refresh_prefilter", False)))
    finally:
        client.close()

    total = manifest.total_requests()
    logger.info("Download complete. Total API requests: %d", total)
    return 0


def _report_date_range(manifest: Any) -> list[str]:
    lines = ["## 1. Date Range and Trading Days", ""]

    # Discover the range from manifest daily keys
    daily_keys = sorted(k for k in manifest.all_keys("daily") if len(k) == 4 and k.isdigit())
    if not daily_keys:
        lines.append("No daily data found in manifest.")
    else:
        years = [int(k) for k in daily_keys]
        lines.append(f"- Daily bar years in manifest: {min(years)} – {max(years)}")
        complete = sum(1 for k in daily_keys if manifest.is_complete("daily", k))
        lines.append(f"- Complete years: {complete}")

    # Count trading days with prefilter data
    prefilter_keys = sorted(
        k for k in manifest.all_keys("prefilter") if len(k) == 10
    )
    lines.append(f"- Prefilter days in manifest: {len(prefilter_keys)}")
    if prefilter_keys:
        lines.append(f"- Prefilter range: {prefilter_keys[0]} → {prefilter_keys[-1]}")
    lines.append("")
    return lines


def _report_prefilter_universe(prefilter_dir: Path) -> list[str]:
    import pandas as pd  # noqa: PLC0415

    from backtest.cache import read_parquet  # noqa: PLC0415

    lines = ["## 2. Pre-filter Universe P(d) Statistics", ""]
    sym_counts: list[int] = []
    for yr_path in sorted(prefilter_dir.glob("*.parquet")):
        try:
            pf = read_parquet(yr_path)
            for _d_iso, grp in pf.groupby("date"):
                sym_counts.append(len(grp))
        except Exception as exc:  # noqa: BLE001 — best-effort report: the failure is written into the report
            lines.append(f"  Warning: could not read {yr_path}: {exc}")

    if sym_counts:
        sym_series = pd.Series(sym_counts)
        lines.append(
            f"- Symbols per day — min: {sym_series.min()}, "
            f"median: {int(sym_series.median())}, max: {sym_series.max()}"
        )
    else:
        lines.append("- No prefilter data found.")
    lines.append("")
    return lines


def _symbol_day_has_gap(times: list[str]) -> bool:
    """Any gap > 5 minutes (+10 s slop) between consecutive bar timestamps."""
    prev_t = datetime.fromisoformat(times[0].replace("Z", "+00:00"))
    for t_str in times[1:]:
        t = datetime.fromisoformat(t_str.replace("Z", "+00:00"))
        if (t - prev_t).total_seconds() > 310:  # > 5 min + 10s slop
            return True
        prev_t = t
    return False


def _minute_gap_counts(minute_dir: Path) -> tuple[int, int]:
    """(candidate-days checked, candidate-days with a gap > 5 min)."""
    from backtest.cache import read_parquet  # noqa: PLC0415

    gap_total = 0
    gap_bad = 0
    for yr_dir in sorted(minute_dir.iterdir()) if minute_dir.exists() else []:
        if not yr_dir.is_dir():
            continue
        for pq_path in sorted(yr_dir.glob("*.parquet")):
            # counted per file: a file that fails part-way keeps the symbols counted so far
            try:
                df = read_parquet(pq_path)
                for _sym, grp in df.groupby("symbol"):
                    # ts is UTC ISO string; we just count bars and check for gaps by
                    # sorting timestamps (no 09:30 → 15:59 ET window filter)
                    times = sorted(grp["ts"].tolist())
                    if len(times) < 2:
                        continue
                    gap_total += 1
                    if _symbol_day_has_gap(times):
                        gap_bad += 1
            except Exception:  # noqa: BLE001 — best-effort report section; logged
                logger.warning("data-report: skipping unreadable minute file %s", pq_path,
                               exc_info=True)
    return gap_total, gap_bad


def _report_minute_coverage(minute_dir: Path) -> list[str]:
    lines = ["## 4. Intraday 1-min Bar Coverage", ""]
    gap_total, gap_bad = _minute_gap_counts(minute_dir)
    if gap_total > 0:
        pct_ok = 100 * (gap_total - gap_bad) / gap_total
        lines.append(f"- Candidate-days checked: {gap_total}")
        lines.append(f"- With no gap > 5 min: {gap_total - gap_bad} ({pct_ok:.1f}%)")
        lines.append(f"- With gap: {gap_bad}")
    else:
        lines.append("- No intraday data found (run download first).")
    lines.append("")
    return lines


# Real US listings that stopped trading inside the 2016-2023 data window (acquisitions,
# bankruptcies, renames). The previous list held placeholders, duplicates, names that
# never delisted and 2023 failures outside the window, so its hit rate meant nothing.
_KNOWN_DELISTED = [
    "SHLD", "CELG", "ALXN", "TWTR", "XLNX", "RTN", "UTX", "MON", "TWX", "ESRX", "CA",
    "RHT", "APC", "ANDV", "SNI", "JCP", "WFT", "PIR", "DO", "WLL", "GNC", "TIF", "LVLT",
    "YHOO", "LNKD", "EMC", "WFM", "STJ", "BRCM", "CVC", "HOT", "KRFT", "SYMC", "MXIM",
    "CERN", "NUAN", "KSU", "DISCA", "VIAC", "CTXS", "INFO", "LLL", "HCN", "BCR", "PCLN",
    "TSO", "STI", "BBT", "CBS", "AGN", "MYL", "ETFC", "AKS", "CXO", "NBL", "VAR", "WCG",
    "FLIR",
]


def _report_survivorship(data_root: Path) -> list[str]:
    from backtest.cache import read_parquet  # noqa: PLC0415

    lines = [
        "## 5. Survivorship Check (Delisted Symbols)",
        "",
        "Known delisted names from 2016–2022 (bankruptcies/acquisitions). "
        "Check if daily bars exist for their trading lifetime.",
        "",
    ]
    seen: set[str] = set()
    deduped = [s for s in _KNOWN_DELISTED if s not in seen and not seen.add(s)]  # type: ignore[func-returns-value]

    assets_path = data_root / "assets.parquet"
    hit = 0
    miss = 0
    if assets_path.exists():
        assets_df = read_parquet(assets_path)
        asset_syms = set(assets_df["symbol"].unique())
        for sym in deduped:
            if sym in asset_syms:
                hit += 1
            else:
                miss += 1
        pct = 100 * hit / len(deduped) if deduped else 0
        lines.append(f"- Checked {len(deduped)} symbols against assets.parquet")
        lines.append(f"- Found in asset list: {hit} ({pct:.0f}%)")
        lines.append(f"- Missing: {miss}")
        if pct < 80:
            lines.append("")
            lines.append(
                "**WARNING: Hit rate < 80%. Results may be biased upward "
                "due to survivorship bias.**"
            )
    else:
        lines.append("- assets.parquet not found — run `download` first.")
    lines.append("")
    return lines


def _reuse_hits(grp: Any) -> Iterator[str]:
    """Yield each date ending a gap > 42 calendar days (~30 sessions) that is followed by
    a > 50% close discontinuity (a generator: a failure part-way keeps earlier hits)."""
    dates = sorted(grp["date"].tolist())
    closes = grp.set_index("date")["close"]
    for i in range(1, len(dates)):
        prev_d = datetime.strptime(dates[i - 1], "%Y-%m-%d").date()
        curr_d = datetime.strptime(dates[i], "%Y-%m-%d").date()
        gap_days = (curr_d - prev_d).days
        if gap_days > 42:  # ~30 trading days
            try:
                prev_close = float(closes[dates[i - 1]])
                curr_close = float(closes[dates[i]])
            except (KeyError, ValueError, TypeError) as exc:
                logger.debug("data-report: reuse check skipped %s: %s", dates[i], exc)
                continue
            if prev_close > 0 and abs(curr_close - prev_close) / prev_close > 0.5:
                yield dates[i]


def _report_ticker_reuse(daily_dir: Path) -> list[str]:
    from backtest.cache import read_parquet  # noqa: PLC0415

    lines = [
        "## 6. Ticker Reuse Exclusions",
        "",
        "Symbols whose daily-bar history has a gap > 30 trading days followed by "
        "a price discontinuity > 50% are flagged as likely ticker reuse.",
        "",
    ]
    reuse_count = 0
    for yr_path in sorted(daily_dir.glob("*.parquet")):
        # counted per file: a file that fails part-way keeps the symbols counted so far
        try:
            df = read_parquet(yr_path)
            for _sym, grp in df.groupby("symbol"):
                for _hit in _reuse_hits(grp):
                    reuse_count += 1
        except Exception:  # noqa: BLE001 — best-effort report section; logged
            logger.warning("data-report: ticker-reuse check skipped %s", yr_path,
                           exc_info=True)

    lines.append(f"- Ticker-reuse candidates found: {reuse_count}")
    lines.append("")
    return lines


def _append_nvda_split_lines(nvda: Any, lines: list[str]) -> None:
    """Append NVDA's closes around the 2024-06-10 split to ``lines``."""
    nvda = nvda.sort_values("date")
    rows_near_split = nvda[
        (nvda["date"] >= "2024-06-07") & (nvda["date"] <= "2024-06-13")
    ]
    if not rows_near_split.empty:
        lines.append("NVDA close prices around 2024-06-10 (split-adjusted):")
        for _, row in rows_near_split.iterrows():
            lines.append(f"  - {row['date']}: {row['close']}")
        lines.append("")
        lines.append(
            "_Human reviewer: check that the price series is continuous "
            "(no 10x jump at the split date)._"
        )


def _report_split_check(daily_dir: Path) -> list[str]:
    from backtest.cache import read_parquet  # noqa: PLC0415

    lines = [
        "## 7. Split-Adjustment Spot Check",
        "",
        "NVDA 2024-06-10 10-for-1 split. Prices before and after should be "
        "continuous in the split-adjusted series.",
        "",
    ]
    nvda_found = False
    for yr_path in sorted(daily_dir.glob("*.parquet")):
        try:
            df = read_parquet(yr_path)
            nvda = df[df["symbol"] == "NVDA"].copy()
            if not nvda.empty:
                nvda_found = True
                _append_nvda_split_lines(nvda, lines)
        except Exception:  # noqa: BLE001 — best-effort report section; logged
            logger.warning("data-report: split check skipped %s", yr_path, exc_info=True)

    if not nvda_found:
        lines.append("- NVDA not found in daily bars — run `download` first.")
    lines.append("")
    return lines


def _append_sample_day(df: Any, d_iso: Any, lines: list[str]) -> None:
    day_df = df[df["date"] == d_iso].sort_values("volume", ascending=False)
    top_rows = day_df.head(5)
    lines += [
        f"### {d_iso}",
        "",
        "| Symbol | OR Open | OR High | OR Low | OR Close | OR Volume |",
        "|--------|---------|---------|--------|----------|-----------|",
    ]
    for _, row in top_rows.iterrows():
        lines.append(
            f"| {row['symbol']} | {row['open']} | {row['high']} | "
            f"{row['low']} | {row['close']} | {row['volume']} |"
        )
    lines.append("")


def _report_sample_days(opening5_dir: Path) -> list[str]:
    import random  # noqa: PLC0415

    from backtest.cache import read_parquet  # noqa: PLC0415

    lines = [
        "## 8. Sample Candidate Days (Human Review)",
        "",
        "10 candidate-days with OR high/low/volume. "
        "_Human reviewer: compare against a public chart._",
        "",
    ]
    random.seed(42)
    sample_shown = 0
    for yr_path in sorted(opening5_dir.glob("*.parquet")):
        if sample_shown >= 10:
            break
        # per file: a file that fails part-way keeps the days already written
        try:
            df = read_parquet(yr_path)
            days = sorted(df["date"].unique())
            sample_days = random.sample(days, min(10, len(days)))
            for d_iso in sample_days:
                if sample_shown >= 10:
                    break
                _append_sample_day(df, d_iso, lines)
                sample_shown += 1
        except Exception:  # noqa: BLE001 — best-effort report section; logged
            logger.warning("data-report: sample days skipped %s", yr_path, exc_info=True)

    if sample_shown == 0:
        lines.append("- No opening5 data found — run `download` first.")
    lines.append("")
    return lines


def cmd_data_report(args: argparse.Namespace) -> int:
    """Write backtest_runs/data_report.md with stage-1 coverage statistics."""
    from backtest.cache import DATA_ROOT, Manifest  # noqa: PLC0415

    manifest = Manifest()

    lines: list[str] = []
    lines.append("# ALT-ORB Backtest — Stage 1 Data Report")
    lines.append("")
    lines.append(f"Generated: {datetime.utcnow().isoformat()}Z  ")
    lines.append(
        "All results are **BAR_MODELED** (simulated from historical bars, not broker fills)."
    )
    lines.append("")

    lines += _report_date_range(manifest)
    lines += _report_prefilter_universe(DATA_ROOT / "prefilter")
    lines += [
        "## 3. API Request Count",
        "",
        f"- Total requests recorded in manifest: {manifest.total_requests()}",
        "",
    ]
    lines += _report_minute_coverage(DATA_ROOT / "minute")
    lines += _report_survivorship(DATA_ROOT)
    lines += _report_ticker_reuse(DATA_ROOT / "daily")
    lines += _report_split_check(DATA_ROOT / "daily")
    lines += _report_sample_days(DATA_ROOT / "opening5")

    # ── Write report ──────────────────────────────────────────────────────────
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = RUNS_DIR / "data_report.md"
    out_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Data report written to %s", out_path)
    print(f"Report written: {out_path}")
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def _add_download_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """download-regime, download."""
    # download
    dr_ = sub.add_parser("download-regime",
                         help="Download SPY / VIXY daily closes from 2014-06 (regime SMA200 history)")
    dr_.add_argument("--end", type=_parse_date, default=None, metavar="YYYY-MM-DD")
    dr_.add_argument("--force", action="store_true")

    dl = sub.add_parser("download", help="Download stage-1 market data from Alpaca")
    dl.add_argument(
        "--start",
        required=True,
        type=_parse_date,
        metavar="YYYY-MM-DD",
        help="Start date (inclusive)",
    )
    dl.add_argument(
        "--end",
        required=True,
        type=_parse_date,
        metavar="YYYY-MM-DD",
        help="End date (inclusive)",
    )
    dl.add_argument(
        "--feed",
        choices=["sip", "iex"],
        default="sip",
        help="Data feed (default: sip)",
    )
    dl.add_argument(
        "--force",
        action="store_true",
        help="Re-download data even if already cached",
    )
    dl.add_argument(
        "--refresh-prefilter",
        action="store_true",
        help="Recompute prefilter rows (cheap, no network) — e.g. after daily_raw was "
             "first downloaded, so the $5 floor uses unadjusted closes",
    )



def _add_backtest_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """data-report, run, sweep-costs."""
    # data-report
    sub.add_parser("data-report", help="Write backtest_runs/data_report.md")

    # run
    run_p = sub.add_parser("run", help="Run the backtest for a preset")
    run_p.add_argument("--preset", choices=["paper", "production"], default="paper",
                       help="Config preset (default: paper)")
    run_p.add_argument("--start", type=_parse_date, metavar="YYYY-MM-DD",
                       help="Override start date")
    run_p.add_argument("--end", type=_parse_date, metavar="YYYY-MM-DD",
                       help="Override end date")
    run_p.add_argument("--name", default=None, help="Run name (default: preset)")
    run_p.add_argument("--ambiguity-mode", choices=["conservative", "optimistic"],
                       default="conservative",
                       help="Intra-bar ambiguity for production crossings/confirms")

    # sweep-costs
    sc_p = sub.add_parser("sweep-costs", help="Run cost sensitivity grid")
    sc_p.add_argument("--preset", choices=["paper", "production"], default="paper")
    sc_p.add_argument("--start", type=_parse_date, metavar="YYYY-MM-DD")
    sc_p.add_argument("--end", type=_parse_date, metavar="YYYY-MM-DD")



def _add_variant_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """download-premarket, variants."""
    # download-premarket (variants data)
    dp = sub.add_parser("download-premarket",
                        help="Premarket 5-min summaries + 1-min bars for worker_current universe")
    dp.add_argument("--start", required=True, type=_parse_date, metavar="YYYY-MM-DD")
    dp.add_argument("--end", required=True, type=_parse_date, metavar="YYYY-MM-DD")
    dp.add_argument("--feed", choices=["sip", "iex"], default="sip")
    dp.add_argument("--force", action="store_true")
    dp.add_argument("--no-minute-extra", action="store_true",
                    help="Skip fetching 1-min bars for reconstructed worker universes")

    # variants
    vp = sub.add_parser("variants", help="Run candidate-selection variants and compare")
    vp.add_argument("--start", required=True, type=_parse_date, metavar="YYYY-MM-DD")
    vp.add_argument("--end", required=True, type=_parse_date, metavar="YYYY-MM-DD")
    vp.add_argument("--preset", choices=["paper", "production"], default="paper")
    vp.add_argument("--variants", default="baseline,worker_current",
                    help="Comma-separated; first is the comparison reference. "
                         "Built-ins: baseline, worker_current, baseline_no_conflicting_catalyst, "
                         "baseline_confirmed_catalyst, baseline_pm_gap_up")
    vp.add_argument("--slippage-per-share", type=str, default="0.01",
                    help="Adverse $/share per side on fills (default 0.01; try 0.02)")
    vp.add_argument("--slippage-ticks", type=int, default=None,
                    help="Override preset tick slippage per side (default: preset)")
    vp.add_argument("--allow-short", action="store_true",
                    help="Trade shorts too (paper). Default long-only like the worker")
    vp.add_argument("--etf-floor", action="store_true", help="Add SPY/QQQ floor to every arm")
    vp.add_argument("--ambiguity-mode", choices=["conservative", "optimistic"],
                    default="conservative",
                    help="Intra-bar ambiguity for production crossings/confirms")
    vp.add_argument("--agi-url", default=os.environ.get("ALT_AGI_API_URL", ""),
                    help="alt-agi base URL for point-in-time intelligence (optional)")
    vp.add_argument("--agi-from", type=_parse_date, default=None, metavar="YYYY-MM-DD",
                    help="First date alt-agi intelligence exists; earlier days = absent")
    vp.add_argument("--agi-cache", default=None,
                    help="Directory caching alt-agi responses per day (default: run dir)")
    vp.add_argument("--name", default=None, help="Run name (default: variants-<start>-<end>)")



def _add_experiment_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """experiments loop, internal arm/forward commands, PR bots."""
    # experiments (alt-agi experiment loop runner)
    ep = sub.add_parser("experiments", help="Claim and run alt-agi experiments (nightly)")
    ep.add_argument("--once", action="store_true", help="Run at most one experiment")
    ep.add_argument("--deadline-et", default="07:00", metavar="HH:MM",
                    help="Hard deadline (ET): abort a running arm and report failure")
    ep.add_argument("--max-hours", type=float, default=None,
                    help="Also abort after this many hours")
    ep.add_argument("--dry-run", action="store_true",
                    help="No alt-agi calls: run --override/--start/--end locally, print JSON")
    ep.add_argument("--override", action="append", default=[], metavar="NAME=VALUE",
                    help="Dry run: catalog override (VALUE parsed as JSON, else string)")
    ep.add_argument("--start", type=_parse_date, default=None, metavar="YYYY-MM-DD")
    ep.add_argument("--end", type=_parse_date, default=None, metavar="YYYY-MM-DD")
    ep.add_argument("--print-catalog", action="store_true",
                    help="Print the parameter catalog and exit")
    ep.add_argument("--no-nice", action="store_true", help="Do not lower CPU priority")
    ep.add_argument("--phases", default=None, metavar="P[,P]",
                    help="Claim only these phases (primary,replication,forward; default: "
                         "all this runner can run)")
    ep.add_argument("--repost-only", action="store_true",
                    help="Only re-post results persisted while alt-agi was unreachable")

    fd = sub.add_parser("forward-download",
                        help="(internal) download forward-window bars into FORWARD_DATA_DIR")
    fd.add_argument("--start", required=True, type=_parse_date)
    fd.add_argument("--end", required=True, type=_parse_date)
    fd.add_argument("--out", required=True, type=Path)

    ap = sub.add_parser("experiment-arm",
                        help="(internal) run both arms of a replication in a pinned worktree")
    ap.add_argument("--request", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)

    pp = sub.add_parser("experiments-promote",
                        help="Open PRs for PROMOTABLE experiments; sync PR state")
    pp.add_argument("--github-repo", default="rrbanda/alt-backend")
    pp.add_argument("--repo-dir", default=None,
                    help="Local alt-backend clone used for the temporary worktree")

    rp = sub.add_parser("experiments-revert",
                        help="Open REVERT PRs for REVERSAL_PROPOSED experiments; sync state")
    rp.add_argument("--github-repo", default="rrbanda/alt-backend")
    rp.add_argument("--repo-dir", default=None,
                    help="Local alt-backend clone used for the temporary worktree")

    lg = sub.add_parser("levers-guard",
                        help="Open a switch-off PR for an active alt-agi lever alt-agi measured as HURTS")
    # The switch-off edits the deployed config, which lives in the deploy repo.
    lg.add_argument("--github-repo", default="rrbanda/alt-infra")
    lg.add_argument("--repo-dir", required=True,
                    help="Local rrbanda/alt-infra clone used for the temporary worktree")



def _add_drift_and_stage3_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """drift and the stage-3 placeholders."""
    ce = sub.add_parser("calibration-export",
                        help="Write an alt-data entry-slippage calibration record from live "
                             "paper fills (read-only DB)")
    ce.add_argument("--out", type=Path, required=True,
                    help="Directory to write C-<date>-entry-slippage.yaml into")
    ce.add_argument("--since", type=_parse_date, default=date(2026, 12, 7),
                    metavar="YYYY-MM-DD", help="First session to include (default 2026-12-07)")

    dr = sub.add_parser("drift",
                        help="Backtest-vs-live drift report for one live session (read-only)")
    dr.add_argument("--date", type=_parse_date, default=None, metavar="YYYY-MM-DD",
                    help="Session date (default: the latest completed live session)")
    dr.add_argument("--out", type=Path, default=None,
                    help="Report path (default: $BACKTEST_RUNS_DIR/drift/<date>.json, else "
                         "~/.altoguarda/experiment-runner/drift/<date>.json)")
    dr.add_argument("--equity", default=None,
                    help="Sizing equity (default: live account equity minus P&L since D)")
    dr.add_argument("--scope", default=None,
                    help="orb_sessions.scope (default: $ALTOGUARDA_DRIFT_SCOPE, else newest)")
    dr.add_argument("--max-minutes", type=float, default=20.0,
                    help="Abort after this many minutes (exit 1, no report)")

    # Stage 3+ placeholders
    for cmd in ("ablation", "holdout"):
        p = sub.add_parser(cmd, help=f"[Stage 3] {cmd}")
        p.add_argument("rest", nargs=argparse.REMAINDER)



def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backtest.cli",
        description="ALT-ORB backtest tool",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    _add_download_parsers(sub)
    _add_backtest_parsers(sub)
    _add_variant_parsers(sub)
    _add_experiment_parsers(sub)
    _add_drift_and_stage3_parsers(sub)

    return parser


def cmd_run(args: argparse.Namespace) -> int:
    """Run the backtest for a preset."""
    from backtest.config import paper, production  # noqa: PLC0415
    from backtest.engine import run_backtest  # noqa: PLC0415
    from backtest.metrics import compute_metrics  # noqa: PLC0415
    from backtest.report import write_config_json, write_report  # noqa: PLC0415

    if args.preset == "paper":
        cfg = paper()
    else:
        cfg = production()

    # Apply overrides
    if args.start or args.end or args.name:
        from dataclasses import replace  # noqa: PLC0415
        kwargs = {}
        if args.start:
            kwargs["start"] = args.start
        if args.end:
            kwargs["end"] = args.end
        if args.name:
            kwargs["name"] = args.name
        cfg = replace(cfg, **kwargs)

    if getattr(args, "ambiguity_mode", "conservative") != cfg.params.ambiguity_mode:
        from dataclasses import replace  # noqa: PLC0415
        cfg = replace(cfg, params=replace(cfg.params, ambiguity_mode=args.ambiguity_mode))

    run_name = cfg.name
    output_dir = RUNS_DIR / run_name
    output_dir.mkdir(parents=True, exist_ok=True)

    logger.info("Starting backtest run '%s' %s → %s", run_name, cfg.start, cfg.end)
    write_config_json(cfg, output_dir)

    day_results = run_backtest(cfg, output_dir)
    metrics = compute_metrics(day_results, cfg.initial_equity)
    write_report(cfg, metrics, day_results, output_dir)

    logger.info(
        "Run '%s' complete: %d trades, Sharpe=%.2f, return=%.2f%%",
        run_name, metrics.trades, metrics.sharpe, 100 * metrics.total_return,
    )
    print(f"Report: {output_dir / 'report.md'}")
    return 0


def cmd_sweep_costs(args: argparse.Namespace) -> int:
    """Cost sensitivity grid: slippage ticks {0,1,2,3} x commission {0, paper}."""
    from dataclasses import replace  # noqa: PLC0415
    from decimal import Decimal  # noqa: PLC0415

    from backtest.config import CostModel, paper, production  # noqa: PLC0415
    from backtest.engine import run_backtest  # noqa: PLC0415
    from backtest.metrics import compute_metrics  # noqa: PLC0415
    from backtest.report import write_config_json, write_report  # noqa: PLC0415

    base_cfg = paper() if args.preset == "paper" else production()
    if args.start:
        base_cfg = replace(base_cfg, start=args.start)
    if args.end:
        base_cfg = replace(base_cfg, end=args.end)

    slippage_values = [0, 1, 2, 3]
    commission_values = [
        ("zero", Decimal("0")),
        ("paper", base_cfg.costs.commission_per_share),
    ]

    results_summary: list[str] = []
    results_summary.append("# Cost Sensitivity Grid")
    results_summary.append("")
    results_summary.append("| Slippage ticks | Commission/share | Trades | Expectancy R | Sharpe |")
    results_summary.append("|----------------|-----------------|--------|--------------|--------|")

    for slip in slippage_values:
        for comm_name, comm_val in commission_values:
            cost_model = CostModel(
                commission_per_share=comm_val,
                commission_min_per_order=(
                    base_cfg.costs.commission_min_per_order if comm_val > 0 else Decimal("0")
                ),
                slippage_ticks_entry=slip,
                slippage_ticks_exit=slip,
            )
            run_name = f"sweep_slip{slip}_{comm_name}"
            cfg = replace(base_cfg, name=run_name, costs=cost_model)
            out = RUNS_DIR / run_name
            out.mkdir(parents=True, exist_ok=True)
            write_config_json(cfg, out)
            logger.info("sweep: %s", run_name)
            day_results = run_backtest(cfg, out)
            m = compute_metrics(day_results, cfg.initial_equity)
            write_report(cfg, m, day_results, out)
            results_summary.append(
                f"| {slip} | {comm_val} ({comm_name}) | {m.trades} | "
                f"{m.expectancy_r:.3f} | {m.sharpe:.2f} |"
            )

    summary_path = RUNS_DIR / "sweep_costs_summary.md"
    summary_path.write_text("\n".join(results_summary), encoding="utf-8")
    print(f"Sweep complete. Summary: {summary_path}")
    return 0


def cmd_download_premarket(args: argparse.Namespace) -> int:
    """Premarket summaries (+ intraday bars for the reconstructed worker universe)."""
    from backtest.alpaca_data import AlpacaClient  # noqa: PLC0415
    from backtest.cache import DATA_ROOT, Manifest  # noqa: PLC0415
    from backtest.download import download_minute_extra, download_premarket  # noqa: PLC0415
    from backtest.features import PremarketFeatureSource  # noqa: PLC0415
    from backtest.variants import _prefilter_symbols, reconstruct_worker_universe  # noqa: PLC0415

    client = AlpacaClient()
    try:
        manifest = Manifest()
        download_premarket(client, manifest, args.start, args.end, feed=args.feed,
                           force=args.force)
        if not args.no_minute_extra:
            src = PremarketFeatureSource(DATA_ROOT)

            def _need(d: date) -> list[str]:
                return reconstruct_worker_universe(
                    src.features_for(d, _prefilter_symbols(d, DATA_ROOT))
                )

            n = download_minute_extra(client, args.start, args.end, _need, feed=args.feed)
            logger.info("minute-extra requests: %d", n)
    finally:
        client.close()
    return 0


def cmd_variants(args: argparse.Namespace) -> int:
    """Run variants over a date range and write variants.md / variants.json."""
    import json  # noqa: PLC0415
    from dataclasses import asdict, replace  # noqa: PLC0415
    from decimal import Decimal  # noqa: PLC0415

    from backtest.cache import DATA_ROOT  # noqa: PLC0415
    from backtest.config import paper, production  # noqa: PLC0415
    from backtest.features import (  # noqa: PLC0415
        AltAgiFeatureSource,
        CompositeFeatureSource,
        PremarketFeatureSource,
    )
    from backtest.variants import builtin_variants, render_report, run_variants  # noqa: PLC0415

    registry = builtin_variants()
    names = [n.strip() for n in args.variants.split(",") if n.strip()]
    unknown = [n for n in names if n not in registry]
    if unknown:
        logger.error("unknown variants: %s (known: %s)", unknown, sorted(registry))
        return 1
    needs_agi = [n for n in names if registry[n].needs_agi]
    if needs_agi and not args.agi_url:
        logger.error("variants %s need alt-agi features — pass --agi-url (or ALT_AGI_API_URL); "
                     "without it every catalyst reads as absent", needs_agi)
        return 1

    base = paper() if args.preset == "paper" else production()
    params = replace(base.params, allow_short=bool(args.allow_short),
                     include_etf_floor=bool(args.etf_floor or base.params.include_etf_floor),
                     ambiguity_mode=getattr(args, "ambiguity_mode", "conservative"))
    costs = replace(base.costs, slippage_per_share=Decimal(args.slippage_per_share))
    if args.slippage_ticks is not None:
        costs = replace(costs, slippage_ticks_entry=args.slippage_ticks,
                        slippage_ticks_exit=args.slippage_ticks)
    run_name = args.name or f"variants-{args.start}-{args.end}"
    cfg = replace(base, name=run_name, start=args.start, end=args.end, params=params,
                  costs=costs)
    out_root = RUNS_DIR / run_name
    out_root.mkdir(parents=True, exist_ok=True)

    sources: list = [PremarketFeatureSource(DATA_ROOT)]  # type: ignore[type-arg]
    agi_source = None
    if args.agi_url:
        agi_source = AltAgiFeatureSource(
            args.agi_url, token=os.environ.get("ALT_AGI_API_TOKEN", ""),
            available_from=args.agi_from,
            cache_dir=Path(args.agi_cache) if args.agi_cache else out_root / "agi_cache",
        )
        sources.append(agi_source)
    features = CompositeFeatureSource(sources)

    arms = run_variants(cfg, [registry[n] for n in names], out_root, features, DATA_ROOT)
    meta = {
        "start": args.start, "end": args.end, "preset": args.preset,
        "long_only": not args.allow_short, "slippage_per_share": args.slippage_per_share,
        "slippage_ticks": costs.slippage_ticks_entry, "features": features.name,
        "agi_unavailable_days": sorted(
            d.isoformat() for d in (agi_source.unavailable_days if agi_source else ())
        ),
    }
    (out_root / "variants.md").write_text(render_report(arms, meta), encoding="utf-8")
    (out_root / "variants.json").write_text(json.dumps(
        {"meta": meta, "arms": [{k: v for k, v in asdict(a).items() if k != "r_values"}
                                for a in arms]}, default=str, indent=2), encoding="utf-8")
    for a in arms:
        print(f"{a.name:40s} trades={a.trades:5d} avgR={a.avg_r:+.3f} "
              f"win={a.win_rate:.1%} sharpe={a.sharpe:.2f} maxDD={a.max_dd:.1%}")
    print(f"Report: {out_root / 'variants.md'}")
    if meta["agi_unavailable_days"] and needs_agi:
        logger.error("alt-agi was unavailable on %d day(s) %s — catalyst arms %s are biased; "
                     "re-run (failed days are not cached)",
                     len(meta["agi_unavailable_days"]), meta["agi_unavailable_days"], needs_agi)
        return 1
    return 0


def _experiments_runs_dir() -> Path:
    return Path(os.environ.get("BACKTEST_RUNS_DIR", "backtest_runs/experiments"))


def _parse_override(raw: str) -> tuple[str, object]:
    import json  # noqa: PLC0415
    name, sep, value = raw.partition("=")
    if not sep or not name:
        raise SystemExit(f"--override must be NAME=VALUE, got {raw!r}")
    try:
        return name, json.loads(value)
    except json.JSONDecodeError:
        return name, value


def _experiments_deadline(args: argparse.Namespace, deps: RunnerDeps,
                          now: datetime) -> datetime | int:
    """Quiet-hours / deadline preflight: the run deadline, or an exit code (2)."""
    from backtest import experiment_runner as er  # noqa: PLC0415

    if er.in_quiet_hours(now, deps.is_trading_day):
        logger.error("refusing to run during 07:30-16:15 ET on a NYSE trading day")
        return 2
    if not args.no_nice:
        try:
            os.nice(19)
        except OSError:
            pass
    try:
        deadline: datetime = er.next_deadline(now, args.deadline_et, args.max_hours,
                                              deps.is_trading_day)
    except ValueError as exc:
        logger.error("--deadline-et: %s", exc)
        return 2
    if er.too_close_to_deadline(now, deadline):
        logger.error("refusing to start: less than %d minutes before the deadline %s",
                     er.MIN_RUN_MINUTES, deadline.isoformat())
        return 2
    return deadline


def _experiments_dry_run(args: argparse.Namespace, deps: RunnerDeps, runs_dir: Path,
                         deadline: datetime) -> int:
    import json  # noqa: PLC0415

    from backtest import experiment_runner as er  # noqa: PLC0415
    from backtest.experiment_catalog import build_catalog  # noqa: PLC0415

    if not (args.start and args.end and args.override):
        logger.error("--dry-run needs --start, --end and at least one --override")
        return 2
    overrides = dict(_parse_override(o) for o in args.override)
    ise, oss = er.split_dates(args.start, args.end)
    claim = er.Claim(experiment_id="dry-run", claim_id="dry-run", phase="primary",
                     start=args.start, end=args.end, in_sample_end=ise, oos_start=oss,
                     overrides=overrides, catalog_version=None)
    deps = dataclasses.replace(deps, engine_ref=er.describe_ref)  # local only
    catalog = build_catalog(engine_ref=deps.engine_ref())
    body = er.execute_claim(claim, runs_dir=runs_dir, deadline=deadline, deps=deps,
                            catalog_version=catalog["catalog_version"],
                            require_clean=False)
    print(json.dumps(body, indent=2))
    return 0


def _experiments_repost(client: AltAgiClient, runs_dir: Path, now: datetime) -> int:
    from backtest import experiment_runner as er  # noqa: PLC0415

    try:
        n = er.repost_pending(client, runs_dir, now)
    except Exception as exc:  # noqa: BLE001 — alt-agi unreachable: retried next run
        logger.error("re-post failed (results stay pending): %s", exc)
        return 1
    finally:
        client.close()
    logger.info("re-posted %d pending result(s)", n)
    return 0


def _experiments_phases(
    args: argparse.Namespace,
) -> tuple[list[str] | None, bool]:
    """(claim phases or None = all, ok); ok=False after logging an unknown --phases."""
    from backtest import experiment_runner as er  # noqa: PLC0415

    if not args.phases:
        return None, True
    asked = [p.strip() for p in args.phases.split(",") if p.strip()]
    unknown = [p for p in asked if p not in er.PHASES]
    if unknown or not asked:
        logger.error("--phases: unknown %s (known: %s)", unknown, list(er.PHASES))
        return None, False
    return er.claim_phases(asked), True


def _experiments_loop(args: argparse.Namespace, client: AltAgiClient, deps: RunnerDeps,
                      runs_dir: Path, deadline: datetime,
                      phases: list[str] | None) -> int:
    from backtest import experiment_runner as er  # noqa: PLC0415

    try:
        worst = 0
        while True:
            rc = er.run_once(client, runs_dir=runs_dir, deadline=deadline, deps=deps,
                             phases=phases)
            if rc == er.RC_IDLE:
                return worst
            worst = max(worst, rc)
            # a failed claim stops the loop: alt-agi would hand the same window straight
            # back (attempts are for transient trouble, retried on the next night)
            if args.once or rc in (1, 2) or deps.now() >= deadline:
                return worst
    finally:
        client.close()


def cmd_experiments(args: argparse.Namespace) -> int:
    import json  # noqa: PLC0415

    from backtest import experiment_runner as er  # noqa: PLC0415
    from backtest.experiment_catalog import build_catalog  # noqa: PLC0415

    if args.print_catalog:
        print(json.dumps(build_catalog(engine_ref=er.describe_ref()), indent=2))
        return 0
    deps = er.RunnerDeps()
    now = deps.now()
    deadline = _experiments_deadline(args, deps, now)
    if isinstance(deadline, int):
        return deadline
    runs_dir = _experiments_runs_dir()
    logger.info("experiments: runs_dir=%s deadline=%s", runs_dir, deadline.isoformat())

    if args.dry_run:
        return _experiments_dry_run(args, deps, runs_dir, deadline)

    url = os.environ.get("ALT_AGI_API_URL", "http://localhost:8090")
    token = os.environ.get(er.TOKEN_ENV, "")
    if not token:
        logger.error("%s is not set", er.TOKEN_ENV)
        return 2
    client = er.AltAgiClient(url, token)
    if args.repost_only:
        return _experiments_repost(client, runs_dir, now)
    phases, ok = _experiments_phases(args)
    if not ok:
        client.close()
        return 2
    return _experiments_loop(args, client, deps, runs_dir, deadline, phases)


def cmd_experiments_promote(args: argparse.Namespace) -> int:
    from backtest import experiment_runner as er  # noqa: PLC0415
    from backtest.experiment_promoter import TOKEN_ENV, Promoter  # noqa: PLC0415

    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        logger.error("%s is not set", TOKEN_ENV)
        return 2
    url = os.environ.get("ALT_AGI_API_URL", "http://localhost:8090")
    client = er.AltAgiClient(url, token)
    try:
        promoter = Promoter(client=client, github_repo=args.github_repo,
                            repo_dir=Path(args.repo_dir) if args.repo_dir else er.REPO_ROOT)
        return promoter.run_all()
    finally:
        client.close()


def cmd_experiments_revert(args: argparse.Namespace) -> int:
    from backtest import experiment_runner as er  # noqa: PLC0415
    from backtest.experiment_promoter import TOKEN_ENV, Promoter  # noqa: PLC0415

    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        logger.error("%s is not set", TOKEN_ENV)
        return 2
    url = os.environ.get("ALT_AGI_API_URL", "http://localhost:8090")
    client = er.AltAgiClient(url, token)
    try:
        promoter = Promoter(client=client, github_repo=args.github_repo,
                            repo_dir=Path(args.repo_dir) if args.repo_dir else er.REPO_ROOT)
        return promoter.run_reversals()
    finally:
        client.close()


def cmd_levers_guard(args: argparse.Namespace) -> int:
    from backtest import experiment_runner as er  # noqa: PLC0415
    from backtest.experiment_promoter import TOKEN_ENV, Promoter  # noqa: PLC0415
    from backtest.lever_guard import LeverGuard  # noqa: PLC0415

    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        logger.error("%s is not set", TOKEN_ENV)
        return 2
    url = os.environ.get("ALT_AGI_API_URL", "http://localhost:8090")
    client = er.AltAgiClient(url, token)
    try:
        promoter = Promoter(client=client, github_repo=args.github_repo,
                            repo_dir=Path(args.repo_dir))
        return LeverGuard(promoter=promoter).run()
    finally:
        client.close()


def cmd_forward_download(args: argparse.Namespace) -> int:
    """Child process of the experiment runner: BACKTEST_DATA_DIR is the forward root."""
    import json  # noqa: PLC0415

    from backtest.forward_data import ForwardDataError, download_forward  # noqa: PLC0415

    research = os.environ.get("FORWARD_RESEARCH_DATA_DIR", "").strip()
    result: dict[str, object]
    try:
        from backtest.alpaca_data import market_data_client  # noqa: PLC0415
        # paper key pair, but the transport can only reach data.alpaca.markets
        client = market_data_client()
        try:
            result = download_forward(args.start, args.end, client=client,
                                      research_root=Path(research) if research else None)
        finally:
            client.close()
    except ForwardDataError as exc:
        result = {"ok": False, "error": f"ForwardDataError: {exc}"}
    except Exception as exc:  # noqa: BLE001 — always report to the parent runner
        # e.g. KeyError for missing ALPACA_* credentials (names the variable only)
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def cmd_download_regime(args: argparse.Namespace) -> int:
    from backtest.alpaca_data import market_data_client  # noqa: PLC0415
    from backtest.cache import Manifest  # noqa: PLC0415
    from backtest.download import download_regime_daily  # noqa: PLC0415
    rclient = market_data_client()
    try:
        download_regime_daily(rclient, Manifest(), end=args.end, force=args.force)
    finally:
        rclient.close()
    return 0


def cmd_experiment_arm(args: argparse.Namespace) -> int:
    from backtest.experiment_runner import run_arm_request  # noqa: PLC0415
    return run_arm_request(args.request, args.out)


def cmd_drift(args: argparse.Namespace) -> int:
    from decimal import Decimal  # noqa: PLC0415

    from backtest.drift import run as run_drift  # noqa: PLC0415
    return run_drift(d=args.date, out=args.out,
                     equity=Decimal(args.equity) if args.equity else None,
                     scope=args.scope, max_minutes=args.max_minutes)


def cmd_calibration_export(args: argparse.Namespace) -> int:
    """Exit 0 with a record written, 0 with nothing to write (no fills yet), 2 on setup error."""
    import yaml  # noqa: PLC0415

    from backtest.calibration import DB_ENV, load_fills, summarize  # noqa: PLC0415

    dsn = os.environ.get(DB_ENV, "")
    if not dsn:
        logger.error("%s is not set", DB_ENV)
        return 2
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    today = datetime.now(ZoneInfo("America/New_York")).date()
    record = summarize(load_fills(dsn, args.since), today)
    if record is None:
        logger.info("calibration-export: no filled entries since %s", args.since)
        return 0
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"{record['id']}.yaml"
    path.write_text(yaml.safe_dump(record, sort_keys=False, width=100))
    logger.info("calibration-export: wrote %s (n=%d)", path, record["sample"]["n"])
    return 0


def cmd_not_implemented(args: argparse.Namespace) -> int:
    logger.error("'%s' is not yet implemented (stage 3)", args.command)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    commands: dict[str, Callable[[argparse.Namespace], int]] = {
        "download-regime": cmd_download_regime,
        "download": cmd_download,
        "data-report": cmd_data_report,
        "run": cmd_run,
        "sweep-costs": cmd_sweep_costs,
        "download-premarket": cmd_download_premarket,
        "variants": cmd_variants,
        "experiments": cmd_experiments,
        "experiments-promote": cmd_experiments_promote,
        "experiments-revert": cmd_experiments_revert,
        "levers-guard": cmd_levers_guard,
        "forward-download": cmd_forward_download,
        "experiment-arm": cmd_experiment_arm,
        "drift": cmd_drift,
        "calibration-export": cmd_calibration_export,
        "ablation": cmd_not_implemented,
        "holdout": cmd_not_implemented,
    }
    handler = commands.get(args.command)
    if handler is not None:
        return handler(args)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
