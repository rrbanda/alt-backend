#!/usr/bin/env python3
"""Refuse a deploy while the trading stack is working, unless explicitly forced.

ansible/deploy.yml calls this before changing anything. Recreating pods restarts
orb-worker, and doing that mid-session would interrupt live paper trading. A deploy is
refused on an NYSE trading day from 07:30 ET (premarket work starts ~08:00) until 15
minutes after the close: 16:15 ET, or 13:15 ET on early-close days. Holidays and
weekends are open. ``--force`` (playbook: ``-e force_market_hours=true``) overrides.

The NYSE calendar is computed from its published rules, using only the standard
library, so the deploy host needs no extra packages. A one-off closure (e.g. a
national day of mourning) cannot be computed; such a day is treated as a trading day,
which only means the deploy waits until the evening. That is the safe side.

Usage:
    python3 scripts/deploy_window_guard.py            # exit 0 = proceed, 1 = refused
    python3 scripts/deploy_window_guard.py --force    # always exit 0, warns in window
"""
from __future__ import annotations

import sys
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
BLOCK_START_ET = time(7, 30)
REGULAR_CLOSE_ET = time(16, 0)
EARLY_CLOSE_ET = time(13, 0)
CLOSE_BUFFER = timedelta(minutes=15)


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (Anonymous Gregorian algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date | None:
    """Saturday → Friday, Sunday → Monday."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=64)
def nyse_holidays(year: int) -> frozenset[date]:
    mon, thu = 0, 3
    h: set[date | None] = {
        # New Year's Day: Sunday → Monday; a Saturday New Year is NOT observed on Dec 31.
        date(year, 1, 1) if date(year, 1, 1).weekday() < 5
        else (date(year, 1, 2) if date(year, 1, 1).weekday() == 6 else None),
        _nth_weekday(year, 1, mon, 3),          # Martin Luther King Jr. Day
        _nth_weekday(year, 2, mon, 3),          # Washington's Birthday
        _easter(year) - timedelta(days=2),      # Good Friday
        _last_weekday(year, 5, mon),            # Memorial Day
        _observed(date(year, 7, 4)),            # Independence Day
        _nth_weekday(year, 9, mon, 1),          # Labor Day
        _nth_weekday(year, 11, thu, 4),         # Thanksgiving
        _observed(date(year, 12, 25)),          # Christmas
    }
    if year >= 2022:
        h.add(_observed(date(year, 6, 19)))     # Juneteenth
    return frozenset(d for d in h if d is not None and d.year == year)


def market_close_et(d: date) -> time | None:
    """Close time for an NYSE trading day, or None when the market is closed."""
    if d.weekday() >= 5 or d in nyse_holidays(d.year):
        return None
    jul3 = date(d.year, 7, 3)
    early = {
        _nth_weekday(d.year, 11, 3, 4) + timedelta(days=1),   # day after Thanksgiving
        *( [jul3] if jul3.weekday() < 4 else [] ),            # Jul 3, Mon–Thu
        *( [date(d.year, 12, 24)] if date(d.year, 12, 24).weekday() < 4 else [] ),
    }
    return EARLY_CLOSE_ET if d in early else REGULAR_CLOSE_ET


def in_market_window(now: datetime) -> bool:
    """True from 07:30 ET until close + 15 min on an NYSE trading day. ``now`` must be aware."""
    local = now.astimezone(ET)
    close = market_close_et(local.date())
    if close is None:
        return False
    end = (datetime.combine(local.date(), close) + CLOSE_BUFFER).time()
    return BLOCK_START_ET <= local.time() <= end


def decide(now: datetime, force: bool = False) -> tuple[bool, str]:
    """(proceed, reason). Pure."""
    local = now.astimezone(ET)
    stamp = local.strftime("%a %Y-%m-%d %H:%M %Z")
    close = market_close_et(local.date())
    if close is None:
        return True, f"market closed today ({stamp})"
    if not in_market_window(now):
        return True, f"outside the trading window ({stamp})"
    if force:
        return True, f"FORCED deploy during the trading window ({stamp}) — orb-worker will restart"
    end = (datetime.combine(local.date(), close) + CLOSE_BUFFER).time()
    return False, (
        f"refused: {stamp} is inside the trading window {BLOCK_START_ET:%H:%M}-{end:%H:%M} ET "
        "(NYSE trading day). A deploy restarts the trading stack; re-run after "
        f"{end:%H:%M} ET or pass -e force_market_hours=true."
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    proceed, reason = decide(datetime.now(UTC), force="--force" in args)
    print(f"deploy window: {reason}")
    return 0 if proceed else 1


if __name__ == "__main__":
    sys.exit(main())
