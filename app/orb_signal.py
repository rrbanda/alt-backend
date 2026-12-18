"""ORB signal validation — entry preconditions, pricing, quote classification, and exposure checks.

Pure functions and lightweight I/O helpers used before order submission.
No DB writes, no order placement — read-only validation boundary.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import ORBSessionState
from app.research import alt_orb

logger = __import__("structlog").get_logger(__name__)


async def _query_live_exposure(
    db: AsyncSession,
    session_id: str,
    symbol: str,
    session: ORBSessionState | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return (open_risk_usd, gross_used_usd, symbol_used_usd) from authoritative DB state.

    F8: replaces process-local sess.active_positions scan that fails after restart.
    Returns all Decimal values; 0 when no matching rows exist.
    """
    rows = (
        (
            await db.execute(
                text("""
                SELECT symbol, planned_entry_price, planned_quantity, planned_risk_usd
                FROM   orb_positions
                WHERE  session_id = :sid
                  AND  state NOT IN ('CLOSED','CANCELED','REJECTED')
            """),
                {"sid": session_id},
            )
        )
        .mappings()
        .all()
    )

    with localcontext() as ctx:
        ctx.prec = 60
        open_risk = sum((Decimal(str(r["planned_risk_usd"])) for r in rows), Decimal("0"))
        gross_used = sum(
            (Decimal(str(r["planned_entry_price"])) * int(r["planned_quantity"]) for r in rows),
            Decimal("0"),
        )
        sym_used = sum(
            (
                Decimal(str(r["planned_entry_price"])) * int(r["planned_quantity"])
                for r in rows
                if r["symbol"] == symbol
            ),
            Decimal("0"),
        )
    return open_risk, gross_used, sym_used


def _calculate_entry_limit(
    entry_limit: Decimal,
    or_high: Decimal,
    is_etf_floor: bool,
    is_retest_entry: bool,
    ask: Decimal,
    sym: str = "",
) -> Decimal:
    """Compute the submitted entry limit price.

    Pure function — no side effects, no global state. Extracted for testability.
    There is no profit target (RULE_MANIFEST["exit_rule"] = stop_or_eod): exits are
    the protective stop or the EOD flatten only.
    """
    submitted_limit = entry_limit

    if is_retest_entry and not is_etf_floor:
        # Price already traded above the limit. Per RULE_MANIFEST entry_retest_ttl_seconds
        # the order rests at OR_high + buffer and waits (600s TTL) for a pullback; it never
        # chases the last print (that bought extended moves near the top with an OR-low
        # stop, degrading every R multiple).
        logger.info(
            "retest_limit_resting symbol=%s last=%s limit=%s — waiting for pullback",
            sym,
            ask,
            entry_limit,
        )

    if is_etf_floor:
        logger.info("etf_market_order symbol=%s — market order (zero slippage risk on ETF)", sym)

    return submitted_limit


def _worst_entry_price(
    entry_limit: Decimal, or_high: Decimal, is_etf_floor: bool, last: Decimal
) -> Decimal:
    """Highest price the entry can plausibly fill at — the price sizing and the capital
    reservation must use. A limit order cannot fill above its limit; an ETF market order
    can fill above it, so allow the last print plus the same ATR buffer."""
    if not is_etf_floor:
        return entry_limit
    buffer = max(Decimal("0"), entry_limit - or_high)
    return max(entry_limit, last + buffer)


# Minimum working life an entry order must have before the entry cutoff. With less than
# this left, the entry is refused (ENTRY_CUTOFF_TOO_CLOSE) instead of submitted.
ENTRY_CUTOFF_MIN_TTL_SECONDS = 10


def seconds_until_entry_cutoff(
    now: datetime, session_close: datetime, rules: alt_orb.SessionRules
) -> float:
    """Seconds from `now` until the session's entry cutoff (early-close aware:
    `session_close` is the exchange calendar close). Negative once it has passed. Pure."""
    return (alt_orb.entry_cutoff_time(session_close, rules) - now).total_seconds()


def effective_entry_ttl(
    ttl: int, now: datetime, session_close: datetime | None, rules: alt_orb.SessionRules
) -> int:
    """Cap an entry order's unfilled-cancel TTL so the cancel fires no later than the entry
    cutoff. A resting entry (e.g. the 600 s retest TTL) must not stay live and fill after
    the cutoff. Rounds down; never negative. `session_close=None` (no schedule known)
    leaves the TTL unchanged. Pure."""
    if session_close is None:
        return max(0, ttl)
    remaining = int(seconds_until_entry_cutoff(now, session_close, rules))
    return max(0, min(ttl, remaining))


def entry_cutoff_too_close(
    now: datetime, session_close: datetime, rules: alt_orb.SessionRules
) -> bool:
    """True when less than ENTRY_CUTOFF_MIN_TTL_SECONDS remain before the entry cutoff,
    so a new entry order must not be submitted. Pure."""
    return seconds_until_entry_cutoff(now, session_close, rules) < ENTRY_CUTOFF_MIN_TTL_SECONDS


def _check_entry_preconditions(
    candidate: dict[str, Any],
    trigger_price: Decimal,
    observed_at: datetime,
    session_close: datetime,
    finalized_at: datetime,
    rules: alt_orb.SessionRules,
) -> str | None:
    """Check entry eligibility and pricing preconditions. Pure — no I/O, no globals.

    Returns a rejection reason string when the signal should be dropped,
    or None when the signal may proceed. The caller is responsible for
    persisting the rejection via _persist_signal_rejection.

    Checks (in order):
    1. is_entry_eligible — time-of-day, session frozen, entry window open
    2. entry_limit present (ATR sufficient for a tradable buffer)
    3. trigger_price <= entry_limit (price hasn't run past our limit)
    """
    eligible, reason = alt_orb.is_entry_eligible(
        {"is_bullish": candidate["is_bullish"]},
        observed_at,
        session_close,
        finalized_at,
        rules,
    )
    if not eligible:
        return reason

    if not candidate.get("entry_limit"):
        return "NO_ENTRY_LIMIT"

    if not candidate.get("stop_reference"):
        return "NO_STOP_REFERENCE"

    if trigger_price > candidate["entry_limit"]:
        return "PRICE_EXCEEDS_LIMIT"

    return None


def _check_daily_loss_limit(realized_pnl: Decimal) -> str | None:
    """Check the daily session loss limit. Pure — reads only settings and the given pnl.

    Returns "DAILY_LOSS_LIMIT_REACHED" when the cumulative realized P&L for
    the session has hit or exceeded the configured maximum loss, None otherwise.
    Config validation rejects a malformed limit at startup; if one still gets here the
    gate fails closed (blocks entries) rather than silently disabling the limit.
    """
    max_loss_str = getattr(settings, "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", "NONE")
    if not max_loss_str or max_loss_str == "NONE":
        return None
    try:
        max_loss = Decimal(max_loss_str)
        if realized_pnl <= -abs(max_loss):
            return "DAILY_LOSS_LIMIT_REACHED"
    except Exception as exc:
        logger.error("daily_loss_limit_check_failed err=%s — blocking entries", exc, exc_info=True)
        return "DAILY_LOSS_LIMIT_MISCONFIGURED"
    return None


async def _check_symbol_exclusion(sym: str, session_id: str, executor: Executor) -> bool:
    """Return True if entry is allowed, False if the symbol is held by another strategy.

    Checks for broker positions not tracked by this ORB session. If another
    strategy owns the symbol, we cannot safely sell it as a stop-loss exit.
    Fails open on broker API errors — the position conflict will be handled at fill time.
    """
    try:
        holding_qty = await executor.get_symbol_holding(sym)
        if holding_qty is None:
            return True  # no broker position — allow entry
        # Broker holds shares — verify ORB owns them in this session
        async with _sessions() as db:
            orb_owns = await db.scalar(
                text(
                    "SELECT count(*) FROM orb_positions WHERE session_id=:sid AND symbol=:sym"
                    " AND state NOT IN ('CLOSED','CANCELED','REJECTED')"
                ),
                {"sid": session_id, "sym": sym},
            )
        if not orb_owns:
            logger.info(
                "signal_rejected symbol=%s reason=UNRELATED_HOLDING_EXISTS — quarantining", sym
            )
            return False
        return True
    except Exception as exc:  # noqa: BLE001 — documented fail-open; conflict handled at fill time
        logger.warning("holding_check_failed symbol=%s err=%s — proceeding (fail open)", sym, exc)
        return True


LAST_TRADE_MAX_AGE_SECONDS = 60


def _parse_alpaca_ts(raw: str) -> datetime:
    """Parse an RFC-3339 timestamp; Alpaca sends nanoseconds, Python accepts microseconds."""
    s = raw.replace("Z", "+00:00")
    if "." in s:
        head, rest = s.split(".", 1)
        frac = rest
        tz = ""
        for sep in ("+", "-"):
            if sep in rest:
                frac, tz = rest.split(sep, 1)
                tz = sep + tz
                break
        s = f"{head}.{frac[:6]}{tz}"
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def _latest_trade_price(sym: str, feed: str, executor: Executor) -> Decimal | None:
    """Price of the latest trade, or None if unavailable, non-positive, undated or stale.

    A printed trade is evidence the price actually traded there; a single-venue IEX ask
    can sit far from the market when IEX has no displayed liquidity.
    """
    try:
        tr = await executor.get_latest_trade(sym, feed)
    except Exception as exc:  # noqa: BLE001 — market-data fetch; callers treat None as unavailable
        logger.warning("last_trade_fetch_failed symbol=%s err=%s", sym, exc)
        return None
    price = Decimal(str(tr.get("p", 0) or 0))
    if price <= 0:
        logger.info("last_trade_invalid symbol=%s price=%s", sym, price)
        return None
    raw_ts = tr.get("t")
    if not raw_ts:
        logger.info("last_trade_undated symbol=%s", sym)
        return None
    try:
        age = (datetime.now(UTC) - _parse_alpaca_ts(str(raw_ts))).total_seconds()
    except ValueError:
        logger.info("last_trade_bad_timestamp symbol=%s t=%s", sym, raw_ts)
        return None
    if age > LAST_TRADE_MAX_AGE_SECONDS:
        logger.info("last_trade_stale symbol=%s age=%.1fs", sym, age)
        return None
    return price


async def _fetch_and_classify_quote(
    sym: str,
    entry_limit: Decimal,
    is_etf_floor: bool,
    resolved_feed: str,
    executor: Executor,
) -> tuple[bool, str, Decimal] | None:
    """Fetch the latest trade price and classify the entry type.

    Returns (is_retest_entry, order_type, last_price), or None when no fresh trade
    is available — the caller rejects the signal rather than trading blind.
    """
    order_type = "market" if is_etf_floor else "limit"
    last = await _latest_trade_price(sym, resolved_feed, executor)
    if last is None:
        logger.info("signal_rejected symbol=%s reason=INVALID_QUOTE (no fresh last trade)", sym)
        return None
    is_retest = last > entry_limit
    if is_retest:
        logger.info("last_trade_above_limit symbol=%s last=%s limit=%s — retest entry, ttl=10min",
                    sym, last, entry_limit)
    return is_retest, order_type, last
