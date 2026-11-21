#!/usr/bin/env python3
"""
Step 2 of 3: Pre-register study windows in the database.

Reads the manifest from prepare_backtest.py and calls register_study.register()
atomically. After this succeeds, the window dates, dataset digests, and policy
are locked. No re-registration on a dataset that has already been used.

Must be run BEFORE looking at any results. The locked holdout can only be
opened after the development (and walk-forward) windows are COMPLETE.

Usage:
    python scripts/register_backtest.py --manifest study_manifest.json \\
        --source-ref "SEC_EDGAR:10-Q:2024-accession-list"

Environment:
    DATABASE_URL   or POSTGRES_* vars for the target deployment DB
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", required=True, help="JSON manifest from prepare_backtest.py")
    p.add_argument(
        "--source-ref",
        required=True,
        help="Immutable reference identifying the source dataset (e.g. accession list hash)",
    )
    return p.parse_args()


async def main() -> None:
    args = parse_args()
    manifest = json.loads(Path(args.manifest).read_bytes())

    from app.research.register_study import Study, Window, register
    from app.research.sec_yoy import EVENT_POLICY, VERSION as SEC_VERSION
    from app.research.decisions import digest

    study_id = manifest["studyId"]
    windows = [
        Window(
            phase=w["phase"],
            start=w["start"],
            end=w["end"],
            datasetDigest=w["datasetDigest"],
        )
        for w in manifest["windows"]
    ]

    study = Study(
        studyId=study_id,
        strategyVersion=SEC_VERSION,
        parameterDigest=manifest.get("parameterDigest",digest(EVENT_POLICY)),
        sourceEvidenceRef=args.source_ref,
        windows=windows,
    )

    from app.database import async_session_factory
    async with async_session_factory.begin() as db:
        await register(db, study)

    logging.getLogger().info(
        "Registered study %r with %d windows. Run register_backtest.py for each window in order.",
        study_id,
        len(windows),
    )
    for w in windows:
        logging.getLogger().info("  %s  %s → %s  %s", w.phase, w.start, w.end, w.datasetDigest)


if __name__ == "__main__":
    asyncio.run(main())
