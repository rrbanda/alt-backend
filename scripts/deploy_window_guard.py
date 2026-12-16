#!/usr/bin/env python3
"""Refuse a Mac deploy during US market hours unless explicitly forced.

The Mac deploy workflow tears down and recreates every pod (orb-worker included).
Run mid-session that would kill the live trading stack, so a deploy between 07:30 and
16:15 America/New_York on a weekday is skipped unless it is a manual
workflow_dispatch with force=true. A push to main (workflow_run) can never force.

Usage (GitHub Actions step):
    DEPLOY_EVENT=${{ github.event_name }} DEPLOY_FORCE=<input> \
        python3 scripts/deploy_window_guard.py
Writes ``proceed=true|false`` to $GITHUB_OUTPUT and always exits 0, so callers gate
later steps on the output. Stdlib only.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
BLOCK_START_ET = time(7, 30)   # worker premarket work (scan, universe, regime) starts ~08:00 ET
BLOCK_END_ET = time(16, 15)


def in_market_window(now: datetime) -> bool:
    """True on a weekday between 07:30 and 16:15 ET (inclusive). ``now`` must be aware."""
    local = now.astimezone(ET)
    return local.weekday() < 5 and BLOCK_START_ET <= local.time() <= BLOCK_END_ET


def decide(now: datetime, event_name: str, force: str | bool | None) -> tuple[bool, str]:
    """(proceed, reason). force is honoured only for workflow_dispatch."""
    forced = str(force).strip().lower() == "true"
    stamp = now.astimezone(ET).strftime("%a %Y-%m-%d %H:%M %Z")
    if not in_market_window(now):
        return True, f"outside market hours ({stamp})"
    if event_name == "workflow_dispatch" and forced:
        return True, f"FORCED deploy during market hours ({stamp}) — live stack will restart"
    return False, (
        f"refused: {stamp} is inside the market-hours window "
        f"{BLOCK_START_ET:%H:%M}-{BLOCK_END_ET:%H:%M} ET on a weekday. A deploy tears down "
        "the trading stack; re-run after 16:15 ET or dispatch manually with force=true."
    )


def main() -> int:
    proceed, reason = decide(
        datetime.now(UTC), os.environ.get("DEPLOY_EVENT", ""), os.environ.get("DEPLOY_FORCE")
    )
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"proceed={'true' if proceed else 'false'}\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and not proceed:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## Deploy skipped\n{reason}\n")
    prefix = "" if proceed else "::warning::"
    print(f"{prefix}deploy window: {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
