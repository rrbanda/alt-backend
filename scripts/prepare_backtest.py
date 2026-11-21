#!/usr/bin/env python3
"""
Step 1 of 3: Assemble content-addressed datasets for all study windows.

This script builds the STRAT-002-SEC-EPS-YOY datasets (SEC 10-Q filings + Alpaca IEX
daily prices) for a development window, one or more walk-forward windows, and a locked
holdout window.

Run BEFORE register_backtest.py and BEFORE looking at any results.
Pilot accessions (the four-issuer study) are automatically excluded.

Usage:
    python scripts/prepare_backtest.py \\
        --archive  /path/to/research_archive \\
        --dev-start 2020-01-01 --dev-end 2022-12-31 \\
        --wf-start  2023-01-01 --wf-end  2023-12-31 \\
        --holdout-start 2024-01-01 --holdout-end 2024-12-31 \\
        --cik-map  /path/to/sp500_ciks.json

Outputs a JSON manifest of dataset digests. Pass that file to register_backtest.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import date
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


def _parse_date(s: str) -> date:
    return date.fromisoformat(s)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--archive", required=True, help="Path to PEAD_RESEARCH_ARCHIVE directory")
    p.add_argument("--dev-start", type=_parse_date, required=True)
    p.add_argument("--dev-end", type=_parse_date, required=True)
    p.add_argument("--wf-start", type=_parse_date, action="append", dest="wf_starts", default=[])
    p.add_argument("--wf-end", type=_parse_date, action="append", dest="wf_ends", default=[])
    p.add_argument("--holdout-start", type=_parse_date, required=True)
    p.add_argument("--holdout-end", type=_parse_date, required=True)
    p.add_argument("--cik-map", required=True, help="Point-in-time membership manifest (sourceRef, intervals)")
    p.add_argument("--study-id", default="sec-eps-yoy-v1", help="Study identifier slug")
    p.add_argument("--out", help="Path to write the digest manifest JSON (default: stdout)")
    return p.parse_args()


async def main() -> None:
    args = parse_args()

    if len(args.wf_starts) != len(args.wf_ends):
        sys.exit("--wf-start and --wf-end counts must match")

    archive = Path(args.archive)
    alpaca_key = os.environ.get("ALPACA_KEY_ID", "")
    alpaca_secret = os.environ.get("ALPACA_SECRET_KEY", "")
    if not alpaca_key or not alpaca_secret:
        sys.exit("Set ALPACA_KEY_ID and ALPACA_SECRET_KEY environment variables")

    from app.research.membership import Universe
    from app.research.dataset_assembler import assemble_and_save

    universe=Universe.load(Path(args.cik_map))
    cik_tickers={r.cik:r.symbol for r in universe.intervals}
    logging.getLogger().info("Universe: %d issuers", len(cik_tickers))

    windows: list[tuple[str, date, date]] = [("DEVELOPMENT", args.dev_start, args.dev_end)]
    for ws, we in zip(args.wf_starts, args.wf_ends):
        windows.append(("WALK_FORWARD", ws, we))
    windows.append(("LOCKED_HOLDOUT", args.holdout_start, args.holdout_end))

    manifest: dict = {"studyId": args.study_id, "windows": []}

    for phase, start, end in windows:
        logging.getLogger().info("Building %s dataset %s → %s", phase, start, end)
        digest, path = await assemble_and_save(
            cik_tickers,
            start,
            end,
            archive,
            alpaca_key=alpaca_key,
            alpaca_secret=alpaca_secret,
            universe=universe,
        )
        manifest["windows"].append(
            {"phase": phase, "start": start.isoformat(), "end": end.isoformat(), "datasetDigest": digest}
        )
        logging.getLogger().info("  %s digest: %s", phase, digest)

    out = json.dumps(manifest, indent=2)
    if args.out:
        Path(args.out).write_text(out)
        logging.getLogger().info("Manifest written to %s", args.out)
    else:
        print(out)


if __name__ == "__main__":
    asyncio.run(main())
