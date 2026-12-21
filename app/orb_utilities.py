"""ORB utility functions — pure helpers with no session state dependency.

Extracted from orb_worker.py. All functions here are stateless and can be
imported and tested independently.
"""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import hashlib
import json
from datetime import UTC, date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings

logger = structlog.get_logger(__name__)
ET = ZoneInfo("America/New_York")

# FOMC rate-decision announcement dates (second day of each 2-day meeting, 2 PM ET release).
# ORB false-breakout rate spikes on these days due to pre-announcement positioning and the
# 2 PM volatility spike. No new entries are placed; open positions manage normally via stops.
# Update annually when the Fed publishes the following year's schedule:
#   https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
FOMC_ANNOUNCEMENT_DATES: frozenset[date] = frozenset({
    # 2026 — meetings Jan 27-28, Mar 17-18, Apr 28-29, Jun 16-17, Jul 28-29, Sep 15-16,
    # Oct 27-28, Dec 8-9 (verified against federalreserve.gov 2026-12-17)
    date(2026, 1, 28),
    date(2026, 3, 18),
    date(2026, 4, 29),
    date(2026, 6, 17),
    date(2026, 7, 29),
    date(2026, 9, 16),
    date(2026, 10, 28),
    date(2026, 12, 9),
    # 2027 — meetings Jan 26-27, Mar 16-17, Apr 27-28, Jun 8-9, Jul 27-28, Sep 14-15,
    # Oct 26-27, Nov 16-17; no December meeting. Tentative until confirmed at the
    # preceding meeting — re-check federalreserve.gov after each meeting.
    date(2027, 1, 27),
    date(2027, 3, 17),
    date(2027, 4, 28),
    date(2027, 6, 9),
    date(2027, 7, 28),
    date(2027, 9, 15),
    date(2027, 10, 27),
    date(2027, 11, 17),
})



# CPI release dates (8:30 AM ET — pre-market; ORB entry window opens into the volatility).
# Source: https://www.bls.gov/schedule/news_release/cpi.htm (Nov 2026 onward verified 2026-12-17)
CPI_RELEASE_DATES: frozenset[date] = frozenset({
    # 2026
    date(2026, 1, 14), date(2026, 2, 12), date(2026, 3, 11), date(2026, 4, 10),
    date(2026, 5, 13), date(2026, 6, 10), date(2026, 7, 15), date(2026, 8, 12),
    date(2026, 9, 16), date(2026, 10, 14), date(2026, 11, 10), date(2026, 12, 10),
    # 2027
    date(2027, 1, 13), date(2027, 2, 11), date(2027, 3, 10), date(2027, 4, 13),
    date(2027, 5, 12), date(2027, 6, 10), date(2027, 7, 14), date(2027, 8, 11),
    date(2027, 9, 14), date(2027, 10, 14), date(2027, 11, 10), date(2027, 12, 10),
})

# Non-Farm Payrolls release dates (8:30 AM ET, usually first Friday of the month).
# Source: https://www.bls.gov/schedule/news_release/empsit.htm (Nov 2026 onward verified 2026-12-17)
NFP_RELEASE_DATES: frozenset[date] = frozenset({
    # 2026
    date(2026, 1, 9), date(2026, 2, 6), date(2026, 3, 6), date(2026, 4, 3),
    date(2026, 5, 8), date(2026, 6, 5), date(2026, 7, 2), date(2026, 8, 7),
    date(2026, 9, 4), date(2026, 10, 2), date(2026, 11, 6), date(2026, 12, 4),
    # 2027
    date(2027, 1, 8), date(2027, 2, 5), date(2027, 3, 5), date(2027, 4, 2),
    date(2027, 5, 7), date(2027, 6, 4), date(2027, 7, 2), date(2027, 8, 6),
    date(2027, 9, 3), date(2027, 10, 8), date(2027, 11, 5), date(2027, 12, 3),
})

# Alert when the macro calendar's coverage ends within this many days.
MACRO_CALENDAR_WARN_DAYS = 60


def macro_calendar_coverage_end() -> date:
    """Last date covered by ALL three macro lists (FOMC, CPI, NFP). Pure.

    Conservative: a list is trusted only up to its last listed release date, and the
    earliest of the three ends is returned. After it, a release may be missing from a
    list, and its blackout would silently stop applying.
    """
    return min(
        max(FOMC_ANNOUNCEMENT_DATES), max(CPI_RELEASE_DATES), max(NFP_RELEASE_DATES)
    )


def is_macro_blackout_day(session_date: date) -> str | None:
    """Return the event name if session_date is a high-impact macro release day, else None.

    FOMC, CPI, and NFP release days degrade ORB breakout reliability:
    - FOMC (2 PM ET): pre-announcement chop in the morning, 2 PM spike
    - CPI (8:30 AM ET): gap + reversal pattern at open, false breakouts
    - NFP (8:30 AM ET): same as CPI — market digests during OR window
    """
    if session_date in FOMC_ANNOUNCEMENT_DATES:
        return "FOMC_ANNOUNCEMENT_DAY"
    if session_date in CPI_RELEASE_DATES:
        return "CPI_RELEASE_DAY"
    if session_date in NFP_RELEASE_DATES:
        return "NFP_RELEASE_DAY"
    return None


# Alpaca order statuses. "replaced" ends this order but its replacement (replaced_by) may
# still be working; "done_for_day" cannot fill again today; "calculated" is a completed fill.
ORDER_TERMINAL_STATUSES = frozenset(
    {"filled", "canceled", "expired", "rejected", "replaced", "done_for_day", "calculated"}
)
ORDER_DEAD_STATUSES = frozenset({"canceled", "expired", "rejected", "done_for_day"})
ORDER_WORKING_STATUSES = frozenset(
    {
        "new", "partially_filled", "accepted", "pending_new", "held", "pending_replace",
        "pending_cancel", "accepted_for_bidding", "stopped", "suspended",
    }
)

# Exit reason of a closed position, keyed by the orb_commands type of the sell that closed
# it. EXIT is the market liquidation submitted by eod_liquidation (end of day, or a
# kill-switch / loss-limit flatten). There is no profit target (ADR-008): "target_hit" only
# counts a legacy TARGET leg. These are also the session_stats counter names.
EXIT_REASON_BY_COMMAND: dict[str, str] = {
    "STOP": "stopped",
    "EXIT": "eod",
    "EMERGENCY_EXIT": "emergency",
    "TARGET": "target_hit",
}
# Tie-break when two sell types filled the same quantity: liquidation types first.
_EXIT_PRIORITY = ("EXIT", "EMERGENCY_EXIT", "STOP", "TARGET")


def classify_exit(sell_fills_by_type: collections.abc.Mapping[str, int]) -> str:
    """Exit reason of a closed position from its filled sell quantity per command type.

    The command type that sold the most shares wins (ties go to the liquidation types).
    Returns "unknown" when no sell fill is known. Never infer the reason from the P&L sign:
    an end-of-day exit can be a winner or a loser, and so can a breakeven stop.
    """
    best: str | None = None
    best_qty = 0
    for ctype in _EXIT_PRIORITY:
        qty = int(sell_fills_by_type.get(ctype, 0) or 0)
        if qty > best_qty:
            best, best_qty = ctype, qty
    return EXIT_REASON_BY_COMMAND[best] if best is not None else "unknown"


def next_consecutive_losses(current: int, pnl: Decimal, shares: int) -> int:
    """Losing-streak counter after one close (input of the LIVE-only circuit breaker).

    A losing close extends the streak; a winning close resets it to 0. A 0-P&L close and
    a close with no shares (an entry that never filled) leave it unchanged. Pure.
    """
    if shares <= 0 or pnl == 0:
        return current
    return current + 1 if pnl < 0 else 0


def trailing_losing_streak(closes: collections.abc.Iterable[tuple[Decimal, int]]) -> int:
    """Fold next_consecutive_losses over (pnl, shares) closes given in close order. Pure."""
    streak = 0
    for pnl, shares in closes:
        streak = next_consecutive_losses(streak, pnl, shares)
    return streak

# Broker rejection reasons (from the HTTP error body of a 403/422)
REJECT_INSUFFICIENT_QTY = "INSUFFICIENT_QTY"
REJECT_BUYING_POWER = "INSUFFICIENT_BUYING_POWER"
REJECT_PDT = "PATTERN_DAY_TRADER"
REJECT_HALTED = "SYMBOL_HALTED"
REJECT_OTHER = "BROKER_REJECTED"


def classify_broker_rejection(exc: BaseException) -> str:
    """Map an Alpaca 403/422 error to a rejection reason using its message text.

    Alpaca reuses numeric codes across causes (e.g. 40310000), so the message is the
    discriminator. Unknown messages map to REJECT_OTHER rather than being guessed.
    """
    response = getattr(exc, "response", None)
    if response is None:
        return REJECT_OTHER
    try:
        body = response.json()
        message = str(body.get("message", "")) if isinstance(body, dict) else str(body)
    except Exception:  # noqa: BLE001 — called from error handlers; must never raise (text fallback)
        message = getattr(response, "text", "") or ""
    m = message.lower()
    if "insufficient qty" in m or "held_for_orders" in m or "insufficient quantity" in m:
        return REJECT_INSUFFICIENT_QTY
    if "buying power" in m:
        return REJECT_BUYING_POWER
    if "pattern day" in m or "day trad" in m or "pdt" in m:
        return REJECT_PDT
    if "halt" in m:
        return REJECT_HALTED
    return REJECT_OTHER


def order_failure_reason(exc: BaseException) -> str:
    """Bounded label for orb_orders_failed_total: broker rejection class, http_<code>,
    timeout or error. Never raises."""
    import httpx  # noqa: PLC0415

    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return classify_broker_rejection(exc) if code in (403, 422) else f"http_{code}"
    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError)):
        return "timeout"
    return "error"


def record_order_failure(symbol: str, kind: str, exc: BaseException | None = None,
                         reason: str | None = None) -> None:
    """Count a failed order submission (kind = entry|stop|emergency_exit|eod_exit|
    residual_exit). Metrics must never break the order path."""
    try:
        from app.metrics import orb_orders_failed  # noqa: PLC0415

        why = reason or (order_failure_reason(exc) if exc is not None else "error")
        orb_orders_failed.labels(symbol=symbol, reason=f"{kind}:{why}").inc()
    except Exception:  # noqa: BLE001 — observability only; never fails the caller
        pass


@contextlib.asynccontextmanager
async def _nullctx(obj: object) -> collections.abc.AsyncGenerator[object, None]:
    """No-op async context manager — lets us write 'async with _nullctx(x)' when x is injected."""
    yield obj


# ── AI lever registry (phase 1a) ────────────────────────────────────────────────
#
# alt-agi influences entries only through these levers. Each is reduce-only (or a
# veto) and is attributed per decision (orb_entry.LeverEffect, orb_risk eligibility
# rejection reason). Rule-sourced levers (SPY<SMA200, VIX stress, risk-budget cap)
# are not alt-agi levers and are never switched off here.

LEVER_DOUBTFUL_SIZING = "doubtful_sizing"
LEVER_REGIME_SIZING = "regime_sizing"
LEVER_PREDICTED_RETURN_SCALING = "predicted_return_scaling"
LEVER_MODEL_HAIRCUT = "model_haircut"
LEVER_ELIGIBILITY_EXCLUSION = "eligibility_exclusion"
LEVER_CATALYST_VETO = "catalyst_veto"
AGI_LEVERS: frozenset[str] = frozenset({
    LEVER_DOUBTFUL_SIZING,
    LEVER_REGIME_SIZING,
    LEVER_PREDICTED_RETURN_SCALING,
    LEVER_MODEL_HAIRCUT,
    LEVER_ELIGIBILITY_EXCLUSION,
    LEVER_CATALYST_VETO,
})


def disabled_agi_levers() -> frozenset[str]:
    """alt-agi levers switched off by config. Read once at session start.

    ALT_AGI_LEVERS_ENABLED=false (global kill switch) disables every alt-agi lever.
    ALT_AGI_LEVERS_DISABLED="lever_a,lever_b" disables individual levers; unknown ids
    are logged and ignored. ALT_AGI_DOUBTFUL_SIZING_ENABLED=false disables
    doubtful_sizing. A disabled lever is bypassed (mode "off" in lever_effects).
    """
    if not bool(getattr(settings, "ALT_AGI_LEVERS_ENABLED", True)):
        return AGI_LEVERS
    raw = str(getattr(settings, "ALT_AGI_LEVERS_DISABLED", "") or "")
    ids = {p.strip() for p in raw.split(",") if p.strip()}
    unknown = sorted(ids - AGI_LEVERS)
    if unknown:
        logger.warning("alt_agi_levers_disabled_unknown ids=%s known=%s",
                       ",".join(unknown), ",".join(sorted(AGI_LEVERS)))
    if not bool(getattr(settings, "ALT_AGI_DOUBTFUL_SIZING_ENABLED", True)):
        ids.add(LEVER_DOUBTFUL_SIZING)  # the pre-registry per-lever flag
    return frozenset(ids & AGI_LEVERS)


def _resolve_feed() -> str:
    """Resolve 'auto' to the actual feed that will be used. Paper → IEX only."""
    configured = settings.ALTOGUARDA_PAPER_MARKET_DATA_FEED
    if configured in ("iex", "sip"):
        return configured
    # 'auto': paper accounts cannot access SIP (403); default to IEX
    return "iex"


def _authorized() -> bool:
    """Check authorization conditions per mandate §17 and §21.

    Routes to the live check when TRADING_MODE=LIVE; paper otherwise.
    """
    from app.config import TradingMode  # noqa: PLC0415
    s = settings
    if s.TRADING_MODE == TradingMode.LIVE:
        checks = [
            (s.ALTOGUARDA_LIVE_AUTONOMOUS_APPROVED, "LIVE_AUTONOMOUS_APPROVED_FALSE"),
            (s.ALTOGUARDA_LIVE_EXECUTION_ENABLED, "LIVE_EXECUTION_NOT_ENABLED"),
            (s.ENVIRONMENT == "live", "ENVIRONMENT_NOT_LIVE"),
            (bool(s.ALTOGUARDA_LIVE_ACCOUNT_ID), "LIVE_ACCOUNT_ID_MISSING"),
            (bool(s.ALPACA_KEY_ID), "ALPACA_KEY_MISSING"),
            (bool(s.ALPACA_SECRET_KEY), "ALPACA_SECRET_MISSING"),
        ]
    else:
        checks = [
            (s.ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED, "AUTONOMOUS_APPROVED_FALSE"),
            (s.ENVIRONMENT == "paper", "ENVIRONMENT_NOT_PAPER"),
            (s.TRADING_MODE.value == "PAPER", "TRADING_MODE_NOT_PAPER"),
            (bool(s.ALTOGUARDA_PAPER_ACCOUNT_ID), "PAPER_ACCOUNT_ID_MISSING"),
            (bool(s.ALPACA_KEY_ID), "ALPACA_KEY_MISSING"),
            (bool(s.ALPACA_SECRET_KEY), "ALPACA_SECRET_MISSING"),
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
    """Wait until wall-clock target using 60-second polling chunks.

    asyncio.sleep() uses CLOCK_MONOTONIC which freezes when the Mac host suspends.
    Polling with datetime.now(UTC) uses the real-time clock, so a host sleep
    mid-session never delays OR collection, entry cutoff, or EOD past its scheduled time.
    """
    while True:
        remaining = (target - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return
        await asyncio.sleep(min(60.0, remaining))


# Alias — both names exist in the codebase for semantic clarity at call sites
# (waiting *until* a moment vs sleeping *until* a moment), but the implementation
# is identical. A single implementation prevents drift between the two.
_sleep_until = _wait_until


def _et(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ET).astimezone(UTC)


async def release_reservation(db: AsyncSession, position_id: str) -> None:
    """Release a position's capital reservation (idempotent), in the caller's transaction."""
    await db.execute(
        text("""UPDATE orb_reservations SET state='RELEASED', released_at=now()
                WHERE position_id=:pid AND state!='RELEASED'"""),
        {"pid": position_id},
    )
