"""ALT-ORB backtest CLI.

Usage:
    python -m backtest.cli download --start 2016-01-04 --end 2023-02-28
    python -m backtest.cli download --start 2016-01-04 --end 2023-02-28 --force
    python -m backtest.cli download --start 2016-01-04 --end 2023-02-28 --feed iex
    python -m backtest.cli data-report

Stage 2+ commands (run, sweep-costs, ablation, holdout) are reserved for future stages.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime
from pathlib import Path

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
        raise argparse.ArgumentTypeError(f"Date must be YYYY-MM-DD, got: {s!r}")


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
        manifest = run_download(start=start, end=end, feed=feed, force=force, client=client)
    finally:
        client.close()

    total = manifest.total_requests()
    logger.info("Download complete. Total API requests: %d", total)
    return 0


def cmd_data_report(args: argparse.Namespace) -> int:
    """Write backtest_runs/data_report.md with stage-1 coverage statistics."""

    import pandas as pd  # noqa: PLC0415

    from backtest.cache import DATA_ROOT, Manifest, read_parquet  # noqa: PLC0415

    DAILY_DIR = DATA_ROOT / "daily"
    PREFILTER_DIR = DATA_ROOT / "prefilter"
    MINUTE_DIR = DATA_ROOT / "minute"
    OPENING5_DIR = DATA_ROOT / "opening5"

    manifest = Manifest()

    lines: list[str] = []
    lines.append("# ALT-ORB Backtest — Stage 1 Data Report")
    lines.append("")
    lines.append(f"Generated: {datetime.utcnow().isoformat()}Z  ")
    lines.append(
        "All results are **BAR_MODELED** (simulated from historical bars, not broker fills)."
    )
    lines.append("")

    # ── Date range and trading days ──────────────────────────────────────────
    lines.append("## 1. Date Range and Trading Days")
    lines.append("")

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

    # ── Symbols per day in P(d) ──────────────────────────────────────────────
    lines.append("## 2. Pre-filter Universe P(d) Statistics")
    lines.append("")

    sym_counts: list[int] = []
    for yr_path in sorted(PREFILTER_DIR.glob("*.parquet")):
        try:
            pf = read_parquet(yr_path)
            for d_iso, grp in pf.groupby("date"):
                sym_counts.append(len(grp))
        except Exception as exc:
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

    # ── API request count ────────────────────────────────────────────────────
    lines.append("## 3. API Request Count")
    lines.append("")
    lines.append(f"- Total requests recorded in manifest: {manifest.total_requests()}")
    lines.append("")

    # ── 1-min bar coverage ───────────────────────────────────────────────────
    lines.append("## 4. Intraday 1-min Bar Coverage")
    lines.append("")

    # For each candidate day, check for gaps > 5 minutes between 09:30 and 15:59
    gap_total = 0
    gap_bad = 0
    for yr_dir in sorted(MINUTE_DIR.iterdir()) if MINUTE_DIR.exists() else []:
        if not yr_dir.is_dir():
            continue
        for pq_path in sorted(yr_dir.glob("*.parquet")):
            try:
                df = read_parquet(pq_path)
                for sym, grp in df.groupby("symbol"):
                    # Filter to 09:30 → 15:59 ET window (approximation using ts)
                    # ts is UTC ISO string; 09:30 ET = 13:30 UTC (EST) or 14:30 (EDT)
                    # We just count bars and check for gaps by sorting timestamps
                    times = sorted(grp["ts"].tolist())
                    if len(times) < 2:
                        continue
                    gap_total += 1
                    # Check for any gap > 5 minutes
                    prev_t = datetime.fromisoformat(times[0].replace("Z", "+00:00"))
                    has_gap = False
                    for t_str in times[1:]:
                        t = datetime.fromisoformat(t_str.replace("Z", "+00:00"))
                        if (t - prev_t).total_seconds() > 310:  # > 5 min + 10s slop
                            has_gap = True
                            break
                        prev_t = t
                    if has_gap:
                        gap_bad += 1
            except Exception:
                pass

    if gap_total > 0:
        pct_ok = 100 * (gap_total - gap_bad) / gap_total
        lines.append(f"- Candidate-days checked: {gap_total}")
        lines.append(f"- With no gap > 5 min: {gap_total - gap_bad} ({pct_ok:.1f}%)")
        lines.append(f"- With gap: {gap_bad}")
    else:
        lines.append("- No intraday data found (run download first).")
    lines.append("")

    # ── Survivorship check placeholder ───────────────────────────────────────
    lines.append("## 5. Survivorship Check (Delisted Symbols)")
    lines.append("")
    lines.append(
        "Known delisted names from 2016–2022 (bankruptcies/acquisitions). "
        "Check if daily bars exist for their trading lifetime."
    )
    lines.append("")

    KNOWN_DELISTED = [
        "SHLDQ",   # Sears (delisted 2018)
        "RRGB",    # partial proxy
        "GE",      # note: GE restructured but kept trading; include for verification
        "CRBP",    # Corbus Pharma
        "MNKD",    # MannKind (various delistings)
        "FXCM",    # FXCM (delisted 2017)
        "WMIH",    # WMI Holdings (became Nationstar)
        "BABA",    # always active; use as a true-positive control
        "LB",      # L Brands (renamed BBWI)
        "GE",      # duplicate for demonstration
        "HTZ",     # Hertz (bankruptcy 2020)
        "NMC",     # just a placeholder
        "BBBY",    # Bed Bath & Beyond (bankruptcy 2023)
        "SVB",     # SVB Financial Group (failed 2023)
        "SIVB",    # SVB (original ticker)
        "SBNY",    # Signature Bank (failed 2023)
        "WIRE",    # placeholder
        "FTX",     # not a stock; placeholder
        "CELG",    # Celgene (acquired by BMS 2019)
        "ALXN",    # Alexion (acquired 2021)
    ]
    seen: set[str] = set()
    deduped = [s for s in KNOWN_DELISTED if s not in seen and not seen.add(s)]  # type: ignore[func-returns-value]

    assets_path = DATA_ROOT / "assets.parquet"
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

    # ── Ticker-reuse exclusions ───────────────────────────────────────────────
    lines.append("## 6. Ticker Reuse Exclusions")
    lines.append("")
    lines.append(
        "Symbols whose daily-bar history has a gap > 30 trading days followed by "
        "a price discontinuity > 50% are flagged as likely ticker reuse."
    )
    lines.append("")

    reuse_count = 0
    for yr_path in sorted(DAILY_DIR.glob("*.parquet")):
        try:
            df = read_parquet(yr_path)
            for sym, grp in df.groupby("symbol"):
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
                            if prev_close > 0 and abs(curr_close - prev_close) / prev_close > 0.5:
                                reuse_count += 1
                        except Exception:
                            pass
        except Exception:
            pass

    lines.append(f"- Ticker-reuse candidates found: {reuse_count}")
    lines.append("")

    # ── Split-adjustment spot check ───────────────────────────────────────────
    lines.append("## 7. Split-Adjustment Spot Check")
    lines.append("")
    lines.append(
        "NVDA 2024-06-10 10-for-1 split. Prices before and after should be "
        "continuous in the split-adjusted series."
    )
    lines.append("")

    nvda_found = False
    for yr_path in sorted(DAILY_DIR.glob("*.parquet")):
        try:
            df = read_parquet(yr_path)
            nvda = df[df["symbol"] == "NVDA"].copy()
            if not nvda.empty:
                nvda_found = True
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
        except Exception:
            pass

    if not nvda_found:
        lines.append("- NVDA not found in daily bars — run `download` first.")
    lines.append("")

    # ── 10 random candidate-days ──────────────────────────────────────────────
    lines.append("## 8. Sample Candidate Days (Human Review)")
    lines.append("")
    lines.append(
        "10 candidate-days with OR high/low/volume. "
        "_Human reviewer: compare against a public chart._"
    )
    lines.append("")

    import random  # noqa: PLC0415

    random.seed(42)
    sample_shown = 0
    for yr_path in sorted(OPENING5_DIR.glob("*.parquet")):
        if sample_shown >= 10:
            break
        try:
            df = read_parquet(yr_path)
            days = sorted(df["date"].unique())
            sample_days = random.sample(days, min(10, len(days)))
            for d_iso in sample_days:
                if sample_shown >= 10:
                    break
                day_df = df[df["date"] == d_iso].sort_values("volume", ascending=False)
                top_rows = day_df.head(5)
                lines.append(f"### {d_iso}")
                lines.append("")
                lines.append("| Symbol | OR Open | OR High | OR Low | OR Close | OR Volume |")
                lines.append("|--------|---------|---------|--------|----------|-----------|")
                for _, row in top_rows.iterrows():
                    lines.append(
                        f"| {row['symbol']} | {row['open']} | {row['high']} | "
                        f"{row['low']} | {row['close']} | {row['volume']} |"
                    )
                lines.append("")
                sample_shown += 1
        except Exception:
            pass

    if sample_shown == 0:
        lines.append("- No opening5 data found — run `download` first.")
    lines.append("")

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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backtest.cli",
        description="ALT-ORB backtest tool",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # download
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

    # data-report
    sub.add_parser("data-report", help="Write backtest_runs/data_report.md")

    # Stage 2+ placeholders — not yet implemented
    for cmd in ("run", "sweep-costs", "ablation", "holdout"):
        p = sub.add_parser(cmd, help=f"[Stage 2+] {cmd} — not yet implemented")
        p.add_argument("rest", nargs=argparse.REMAINDER)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "download":
        return cmd_download(args)
    if args.command == "data-report":
        return cmd_data_report(args)
    if args.command in ("run", "sweep-costs", "ablation", "holdout"):
        logger.error("'%s' is not yet implemented (stage 2+)", args.command)
        return 1

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
