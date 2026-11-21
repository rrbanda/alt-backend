#!/usr/bin/env python3
"""
Step 3 of 3: Queue and run a registered study window.

Queues the trial via the API (or directly via trial_registry), then runs the
worker until the trial is complete. Prints the full report.

The locked holdout is only available after the prior window is COMPLETE.
Running the holdout before seeing development results requires that the
holdout was registered before any development trial was run.

Usage:
    # Queue and process one window
    python scripts/run_backtest.py \\
        --manifest study_manifest.json \\
        --window DEVELOPMENT

    # Queue all windows in order (blocked until prior completes)
    python scripts/run_backtest.py \\
        --manifest study_manifest.json \\
        --window WALK_FORWARD

    # Open the holdout (only after walk-forward COMPLETE)
    python scripts/run_backtest.py \\
        --manifest study_manifest.json \\
        --window LOCKED_HOLDOUT

    # Print report without running
    python scripts/run_backtest.py \\
        --manifest study_manifest.json \\
        --window DEVELOPMENT \\
        --report-only

Environment:
    DATABASE_URL, PEAD_RESEARCH_ARCHIVE, ALPACA_KEY_ID must NOT be set
    (research worker must run without broker credentials).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", required=True)
    p.add_argument(
        "--window",
        required=True,
        choices=["DEVELOPMENT", "WALK_FORWARD", "LOCKED_HOLDOUT"],
    )
    p.add_argument(
        "--report-only", action="store_true", help="Print existing report without queuing"
    )
    p.add_argument(
        "--fold", type=int, default=1, help="1-based occurrence within the selected phase"
    )
    return p.parse_args()


def _window(manifest, phase, fold):
    choices = [(i + 1, w) for i, w in enumerate(manifest["windows"]) if w["phase"] == phase]
    if not 1 <= fold <= len(choices):
        sys.exit(f"No such registered fold: {phase} {fold}")
    index, w = choices[fold - 1]
    return f"{manifest['studyId']}:{index}", w


async def _queue_trial(manifest: dict, window_phase: str, fold: int) -> str:
    """Queues the trial for the given window and returns the registry_id."""
    from app.database import async_session_factory
    from app.research.decisions import digest
    from app.research.sec_yoy import EVENT_POLICY
    from app.research.sec_yoy import VERSION as SEC_VERSION
    from app.services.trial_registry import Request, queue

    registry_id, w = _window(manifest, window_phase, fold)

    request = Request(
        strategyVersion=SEC_VERSION,
        datasetDigest=w["datasetDigest"],
        parameterDigest=manifest.get("parameterDigest", digest(EVENT_POLICY)),
        trialRegistryId=registry_id,
        window=window_phase,
    )

    # Fake user with the deployment scope
    from app.config import settings

    user = SimpleNamespace(scope=settings.gate_scope)

    strategy_id = "STRAT-002-SEC-EPS-YOY"
    async with async_session_factory.begin() as db:
        result = await queue(db, user, strategy_id, request)

    logging.getLogger().info("Trial queued: %s (status=%s)", registry_id, result["status"])
    return registry_id


async def _run_one_trial() -> bool:
    """Processes one QUEUED trial. Returns True if processed."""
    from app.research.trial_worker import process_one

    await process_one()
    return True


async def _get_report(registry_id: str) -> dict | None:
    from sqlalchemy import select

    from app.config import settings
    from app.database import async_session_factory
    from app.models.backtest import ResearchTrial

    async with async_session_factory() as db:
        trial = await db.scalar(
            select(ResearchTrial).where(
                ResearchTrial.scope == settings.gate_scope,
                ResearchTrial.mode == settings.TRADING_MODE.value,
                ResearchTrial.registry_id == registry_id,
            )
        )
    if not trial:
        return None
    return {"state": trial.state, "report": trial.report, "trace": trial.trace}


def _print_report(report: dict | None, registry_id: str) -> None:
    if not report:
        print(f"No report found for {registry_id}")
        return
    state = report.get("state")
    r = report.get("report")
    if not r:
        print(f"Trial {registry_id}: state={state}, no report yet")
        return

    print(f"\n{'=' * 60}")
    print(f"Study: {r.get('trialRegistryId')}  strategy: {r.get('strategyVersion')}")
    print(f"Generated: {r.get('generatedAt')}")
    print(f"Status: {r.get('assignedStatus')}")
    print()
    for w in r.get("windows", []):
        print(f"Window [{w['kind']}]  {w['start']} → {w['end']}")
        print(f"  Events:  {w['events']}  Signals: {w['signals']}")
        print(f"  Gross P&L: {w.get('grossPnlUsd', 'N/A')}")
        print(f"  Net P&L:   {w.get('netPnlUsd', 'N/A')}")
        print(f"  Net E(R):  {w.get('netExpectancyR', 'N/A')}")
    print()
    print("Gates:")
    for g in r.get("gates", []):
        status = g.get("status", "?")
        marker = "✓" if status == "PASS" else "✗" if status == "FAIL" else "?"
        print(
            f"  {marker} {g['name']}: {g.get('value', 'N/A')} (threshold {g.get('comparator', '?')} {g.get('threshold', '?')})"
        )
    print()
    for w in r.get("warnings", []):
        print(f"  WARNING: {w}")
    print(f"{'=' * 60}\n")


async def main() -> None:
    args = parse_args()

    # Refuse to run with broker credentials
    if os.environ.get("ALPACA_KEY_ID") or os.environ.get("ALPACA_SECRET_KEY"):
        sys.exit("Unset ALPACA_KEY_ID and ALPACA_SECRET_KEY before running the research worker")

    manifest = json.loads(Path(args.manifest).read_bytes())
    registry_id, _ = _window(manifest, args.window, args.fold)

    if args.report_only:
        report = await _get_report(registry_id)
        _print_report(report, registry_id)
        return

    await _queue_trial(manifest, args.window, args.fold)
    logging.getLogger().info("Processing trial %s ...", registry_id)
    await _run_one_trial()

    report = await _get_report(registry_id)
    _print_report(report, registry_id)

    r = (report or {}).get("report") or {}
    gates = r.get("gates", [])
    all_pass = all(g.get("status") == "PASS" for g in gates) if gates else False
    if all_pass and args.window == "DEVELOPMENT":
        logging.getLogger().info(
            "Development gate PASSED. Run with --window WALK_FORWARD (if any), then --window LOCKED_HOLDOUT."
        )
    elif not all_pass:
        logging.getLogger().warning(
            "One or more gates FAILED. Strategy does not advance to paper qualification. "
            "Review the report and consider a larger universe or different window dates."
        )


if __name__ == "__main__":
    asyncio.run(main())
