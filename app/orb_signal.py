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
from app.research.orb_portfolio import COST_RESERVE_PER_SHARE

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


def _calculate_bracket_pricing(
    entry_limit: Decimal,
    stop_ref: Decimal,
    or_high: Decimal,
    is_etf_floor: bool,
    is_retest_entry: bool,
    ask: Decimal,
    sym: str = "",
) -> tuple[Decimal, Decimal | None]:
    """Compute submitted_limit and bracket target_price for an entry.

    Pure function — no side effects, no global state. Extracted for testability.

    Returns:
        (submitted_limit, target_price)
        target_price is None when risk_per_share <= 0 (stop at or above entry).
    """
    submitted_limit = entry_limit

    if is_retest_entry and not is_etf_floor:
        # Ask is above OR_high — shift limit to current ask + same ATR buffer
        # so the order fills at market price rather than waiting for a retest.
        atr_buffer = entry_limit - or_high  # = 0.025 × ATR by construction
        submitted_limit = ask + atr_buffer
        logger.info(
            "retest_limit_adjusted symbol=%s ask=%s original_limit=%s retest_limit=%s",
            sym,
            ask,
            entry_limit,
            submitted_limit,
        )

    if is_etf_floor:
        logger.info("etf_market_order symbol=%s — market order (zero slippage risk on ETF)", sym)

    target_price: Decimal | None = None
    if stop_ref and stop_ref > 0:
        # Always anchor risk to original entry_limit (= 0.10×ATR above OR high).
        # On retests submitted_limit shifts up with ask, but position sizing was
        # calculated against entry_limit — using submitted_limit would inflate the
        # target and mismatch the actual dollar risk locked by the reservation.
        # Include COST_RESERVE_PER_SHARE to match portfolio sizing math (orb_portfolio.risk_per_share).
        risk_per_share = entry_limit - stop_ref + COST_RESERVE_PER_SHARE
        if risk_per_share > 0:
            target_r = alt_orb.RULE_MANIFEST["profit_target_r"][0]
            target_price = alt_orb.tick_round_down(submitted_limit + target_r * risk_per_share)

    return submitted_limit, target_price


def _check_entry_preconditions(
    candidate: dict[str, Any],
    trigger_price: Decimal,
    observed_at: datetime,
    session_close: datetime,
    finalized_at: datetime,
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
    Fails open when the limit is misconfigured.
    """
    max_loss_str = getattr(settings, "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", "NONE")
    if not max_loss_str or max_loss_str == "NONE":
        return None
    try:
        max_loss = Decimal(max_loss_str)
        if realized_pnl <= -abs(max_loss):
            return "DAILY_LOSS_LIMIT_REACHED"
    except Exception as exc:
        logger.warning("daily_loss_limit_check_failed err=%s — failing open", exc)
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
    except Exception as exc:
        logger.warning("holding_check_failed symbol=%s err=%s — proceeding (fail open)", sym, exc)
        return True


async def _fetch_and_classify_quote(
    sym: str,
    entry_limit: Decimal,
    is_etf_floor: bool,
    resolved_feed: str,
    executor: Executor,
) -> tuple[bool, str, Decimal] | None:
    """Fetch the current ask and classify the entry type.

    Returns (is_retest_entry, order_type, ask) or None if the quote is invalid
    (ask == 0 or bad data). Logs staleness and retest classification.

    Fails open on network errors — a missing quote is not a reason to skip
    the entry; the limit order itself caps the fill price regardless.
    """
    order_type = "market" if is_etf_floor else "limit"
    try:
        qt = await executor.get_latest_quote(sym, resolved_feed)
        ask = Decimal(str(qt.get("ap", 0) or 0))
        if ask <= 0:
            logger.info("signal_rejected symbol=%s reason=INVALID_QUOTE ask=%s", sym, ask)
            return None
        is_retest = ask > entry_limit
        if is_retest:
            logger.info("quote_above_limit symbol=%s ask=%s limit=%s — retest entry, ttl=10min",
                        sym, ask, entry_limit)
        qt_ts = qt.get("t", "")
        if qt_ts:
            age = (datetime.now(UTC) - datetime.fromisoformat(qt_ts.replace("Z", "+00:00"))).total_seconds()
            if age > 30:
                logger.info("quote_stale symbol=%s age=%.1fs — proceeding", sym, age)
        return is_retest, order_type, ask
    except Exception as exc:
        logger.warning("quote_fetch_failed symbol=%s err=%s — proceeding (fail open)", sym, exc)
        return False, order_type, entry_limit  # fail open with entry_limit as ask
