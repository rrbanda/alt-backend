#!/usr/bin/env python3
"""Refuse a deploy during US market hours unless explicitly forced.

ansible/deploy.yml calls this before changing anything. Recreating the service pods
restarts orb-worker, and doing that mid-session would interrupt live paper trading.
So a deploy between 07:30 and 16:15 America/New_York on a weekday is refused unless
``--force`` is given (pass ``-e force_market_hours=true`` to the playbook).

Usage:
    python3 scripts/deploy_window_guard.py            # exit 0 = proceed, 1 = refused
    python3 scripts/deploy_window_guard.py --force    # always exit 0, warns in window

Stdlib only.
"""
from __future__ import annotations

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


def decide(now: datetime, force: bool = False) -> tuple[bool, str]:
    """(proceed, reason). Pure."""
    stamp = now.astimezone(ET).strftime("%a %Y-%m-%d %H:%M %Z")
    if not in_market_window(now):
        return True, f"outside market hours ({stamp})"
    if force:
        return True, f"FORCED deploy during market hours ({stamp}) — orb-worker will restart"
    return False, (
        f"refused: {stamp} is inside the market-hours window "
        f"{BLOCK_START_ET:%H:%M}-{BLOCK_END_ET:%H:%M} ET on a weekday. A deploy restarts "
        "the trading stack; re-run after 16:15 ET or pass -e force_market_hours=true."
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    proceed, reason = decide(datetime.now(UTC), force="--force" in args)
    print(f"deploy window: {reason}")
    return 0 if proceed else 1


if __name__ == "__main__":
    sys.exit(main())
