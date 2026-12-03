"""ORB utility functions — pure helpers with no session state dependency.

Extracted from orb_worker.py. All functions here are stateless and can be
imported and tested independently.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import structlog

from app.config import settings

logger = structlog.get_logger(__name__)
ET = ZoneInfo("America/New_York")


@contextlib.asynccontextmanager
async def _nullctx(obj):
    """No-op async context manager — lets us write 'async with _nullctx(x)' when x is injected."""
    yield obj


def _resolve_feed() -> str:
    """Resolve 'auto' to the actual feed that will be used. Paper → IEX only."""
    configured = settings.ALTOGUARDA_PAPER_MARKET_DATA_FEED
    if configured in ("iex", "sip"):
        return configured
    # 'auto': paper accounts cannot access SIP (403); default to IEX
    return "iex"


def _authorized() -> bool:
    """Check all Paper authorization conditions per mandate §17 and §21."""
    s = settings
    checks = [
        (s.ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED, "AUTONOMOUS_APPROVED_FALSE"),
        (s.ENVIRONMENT == "paper", "ENVIRONMENT_NOT_PAPER"),
        (s.TRADING_MODE.value == "PAPER", "TRADING_MODE_NOT_PAPER"),
        (bool(s.ALTOGUARDA_PAPER_ACCOUNT_ID), "PAPER_ACCOUNT_ID_MISSING"),
        (bool(s.ALPACA_KEY_ID), "ALPACA_KEY_MISSING"),
        (bool(s.ALPACA_SECRET_KEY), "ALPACA_SECRET_MISSING"),
        (not s.ALTOGUARDA_LIVE_EXECUTION_ENABLED, "LIVE_EXECUTION_ENABLED"),
    ]
    for ok, reason in checks:
        if not ok:
            logger.warning("ORB_AUTHORIZATION_FAILED reason=%s", reason)
            return False
    return True


def _position_id(session_id: str, symbol: str, attempt: int = 0) -> str:
    """Deterministic position ID, unique per session+symbol+attempt.

    attempt=0 is the first try (default, backward-compatible).
    attempt=1 is the first re-arm retry, etc.
    Including the attempt count ensures that after a cancelled unfilled
    entry (re-armed via rearm_allowed), the next signal gets a fresh DB
    slot and is not blocked by the previous CLOSED/CANCELED position row.
    """
    raw = json.dumps(["ORB", session_id, symbol, attempt], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


async def _wait_until(target: datetime) -> None:
    """Wait until wall-clock target using 60-second chunks.

    asyncio.sleep() with a large value uses CLOCK_MONOTONIC which freezes
    when the Mac host suspends. Using datetime.now(UTC) on every wake-up
    ensures we always check real wall-clock time, so a Mac sleep mid-session
    never delays OR collection, entry cutoff, or EOD beyond its scheduled time.
    """
    while True:
        remaining = (target - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return
        await asyncio.sleep(min(60.0, remaining))


async def _sleep_until(target: datetime) -> None:
    """Wall-clock sleep in 60-second chunks.

    asyncio.sleep() uses CLOCK_MONOTONIC which may freeze when the Mac host
    suspends (the VM clock pauses). Polling with datetime.now(UTC) uses the
    real-time clock, which is always correct after host wake.
    """
    while True:
        remaining = (target - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return
        await asyncio.sleep(min(60.0, remaining))


def _today_et() -> date:
    return datetime.now(ET).date()


def _et(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ET).astimezone(UTC)
