"""Allocator runner: D2 monthly rebalance plus a daily ledger, in its own process.

Role ``allocator`` in the paper image (``python -IB /ops/runtime.py allocator``). Separate from
ALT-ORB-01 by design: it shares the paper account, never trades a symbol outside
``d2.HELD_SYMBOLS`` (IVV, IEF, BIL, none of which ORB trades), and keeps its own ledger.

Each trading day:
- 15:35 ET on the month's last trading day: decide D2 weights from closes through the previous
  session, size whole shares from the sleeve's NAV, submit market-on-close orders (sells first).
  One rebalance per month (unique row), deterministic client order ids.
- 16:20 ET: apply fills to the ledger, credit cash dividends on their ex-date (Alpaca paper does
  not simulate dividends, so the ledger does), and record holdings, cash and NAV.

The ledger, not the broker position, is D2's record of what it owns. Switched off unless
ALTOGUARDA_ALLOCATOR_ENABLED=true. Paper only (the entrypoint enforces ENVIRONMENT=paper).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time as time_mod
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app import metrics
from app.allocator import d2
from app.config import settings
from app.database import async_session_factory as _sessions

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
REBALANCE_AT = time(15, 35)
LEDGER_AT = time(16, 20)
TERMINAL = {"filled", "canceled", "expired", "rejected", "done_for_day"}


# ── pure helpers ──────────────────────────────────────────────────────────────


def is_last_trading_day_of_month(day: date, trading_days: list[date]) -> bool:
    """True if ``day`` is a trading day and no later trading day shares its month."""
    if day not in trading_days:
        return False
    return not any(d > day and (d.year, d.month) == (day.year, day.month) for d in trading_days)


def target_shares(
    nav: Decimal, weights: dict[str, float], prices: dict[str, Decimal]
) -> dict[str, int]:
    """Whole shares per held symbol (rounded down, so buys never exceed the sleeve NAV)."""
    out: dict[str, int] = {}
    for sym, w in weights.items():
        px = prices[sym]
        if px <= 0:
            raise ValueError(f"{sym}: non-positive price {px}")
        out[sym] = int(math.floor(float(nav) * w / float(px)))
    return out


def order_plan(current: dict[str, int], target: dict[str, int]) -> list[tuple[str, str, int]]:
    """(symbol, side, qty) to move current -> target; sells first, then buys."""
    syms = sorted(set(current) | set(target))
    sells = [
        (s, "sell", current.get(s, 0) - target.get(s, 0))
        for s in syms
        if current.get(s, 0) > target.get(s, 0)
    ]
    buys = [
        (s, "buy", target.get(s, 0) - current.get(s, 0))
        for s in syms
        if target.get(s, 0) > current.get(s, 0)
    ]
    return sells + buys


def nav_of(holdings: dict[str, int], cash: Decimal, prices: dict[str, Decimal]) -> Decimal:
    return cash + sum((Decimal(q) * prices[s] for s, q in holdings.items() if q), Decimal("0"))


@dataclass
class Book:
    """D2's own record: shares held and sleeve cash."""

    holdings: dict[str, int] = field(default_factory=dict)
    cash: Decimal = Decimal("0")


# ── database ──────────────────────────────────────────────────────────────────


async def load_book(before: date | None = None) -> Book:
    """Latest ledger row (strictly before ``before`` when given); else the starting capital."""
    sql = (
        "SELECT holdings, cash_usd FROM alloc_ledger WHERE strategy=:s"
        + (" AND day < :d" if before else "")
        + " ORDER BY day DESC LIMIT 1"
    )
    async with _sessions() as db:
        row = (await db.execute(text(sql), {"s": d2.STRATEGY_ID, "d": before})).mappings().first()
    if row is None:
        return Book({}, Decimal(str(settings.ALTOGUARDA_ALLOCATOR_CAPITAL_USD)))
    h = row["holdings"] if isinstance(row["holdings"], dict) else json.loads(row["holdings"])
    return Book({k: int(v) for k, v in h.items()}, Decimal(str(row["cash_usd"])))


# ── rebalance ─────────────────────────────────────────────────────────────────


async def latest_prices(executor: Any) -> dict[str, Decimal]:
    out = {}
    for sym in d2.HELD_SYMBOLS:
        tr = await executor.get_latest_trade(sym, "iex")
        out[sym] = Decimal(str(tr.get("p") or 0))
    return out


async def signal_closes(executor: Any, through: date) -> dict[str, list[float]]:
    start = (through - timedelta(days=420)).isoformat()
    bars = await executor.get_bars(
        list(d2.SIGNAL_SYMBOLS),
        start,
        through.isoformat(),
        timeframe="1Day",
        feed="sip",
        limit=10000,
        adjustment="split",
    )
    return {s: [float(b["c"]) for b in bars.get(s, [])] for s in d2.SIGNAL_SYMBOLS}


async def rebalance(executor: Any, today: date, trading_days: list[date]) -> str:
    month = f"{today:%Y-%m}"
    rid = f"{d2.STRATEGY_ID}:{month}"
    async with _sessions() as db:
        status = await db.scalar(
            text("SELECT status FROM alloc_rebalances WHERE id=:id"), {"id": rid}
        )
    if status == "submitted":
        return "already_rebalanced"
    if status == "submitting":  # a previous attempt stopped part-way: resume
        await submit_pending(executor, rid)
        return "resumed"
    prev = max(d for d in trading_days if d < today)
    weights, detail = d2.decide(await signal_closes(executor, prev))
    prices = await latest_prices(executor)
    book = await load_book(before=today + timedelta(days=1))
    nav = nav_of(book.holdings, book.cash, prices)
    target = target_shares(nav, weights, prices)
    plan = order_plan(book.holdings, target)
    async with _sessions.begin() as db:
        await db.execute(
            text(
                "INSERT INTO alloc_rebalances (id, strategy, month, signal_date, signals, weights, "
                "target_shares, nav_usd, status) VALUES (:id, :s, :m, :sd, CAST(:sig AS jsonb), "
                "CAST(:w AS jsonb), CAST(:t AS jsonb), :nav, 'submitting')"
            ),
            {
                "id": rid,
                "s": d2.STRATEGY_ID,
                "m": month,
                "sd": prev,
                "sig": json.dumps(detail),
                "w": json.dumps(weights),
                "t": json.dumps(target),
                "nav": nav,
            },
        )
        for sym, side, qty in plan:
            await db.execute(
                text(
                    "INSERT INTO alloc_orders (client_order_id, rebalance_id, symbol, side, qty, "
                    "status) "
                    "VALUES (:c, :r, :sym, :side, :q, 'planned')"
                ),
                {"c": f"d2-{month}-{sym}-{side}", "r": rid, "sym": sym, "side": side, "q": qty},
            )
    await submit_pending(executor, rid)
    metrics.allocator_last_rebalance_timestamp.set(time_mod.time())
    logger.info(
        "allocator_rebalance month=%s weights=%s target=%s orders=%s nav=%s",
        month,
        weights,
        target,
        plan,
        nav,
    )
    return "submitted"


async def submit_pending(executor: Any, rid: str) -> None:
    """Submit this rebalance's planned orders (sells first, as planned) and mark it submitted.

    Client order ids are deterministic, so a retry after a crash never duplicates an order."""
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text(
                        "SELECT client_order_id, symbol, side, qty FROM alloc_orders "
                        "WHERE rebalance_id=:r "
                        "AND status='planned' ORDER BY (side='buy'), symbol"
                    ),
                    {"r": rid},
                )
            )
            .mappings()
            .all()
        )
    for r in rows:
        try:
            res = await executor.submit_market_on_close(
                r["symbol"], r["side"], int(r["qty"]), r["client_order_id"]
            )
            status, boid = res.status, res.broker_order_id
        except Exception as exc:  # noqa: BLE001 — record and continue; the ledger reconciles
            logger.error(
                "allocator_order_failed %s %s %s err=%r",
                r["symbol"],
                r["side"],
                r["qty"],
                exc,
                exc_info=True,
            )
            status, boid = "submit_failed", None
            metrics.allocator_order_failures.inc()
        async with _sessions.begin() as db:
            await db.execute(
                text(
                    "UPDATE alloc_orders SET status=:st, broker_order_id=:b, "
                    "submitted_at=now(), updated_at=now() WHERE client_order_id=:c"
                ),
                {"st": status, "b": boid, "c": r["client_order_id"]},
            )
    async with _sessions.begin() as db:
        await db.execute(
            text("UPDATE alloc_rebalances SET status='submitted' WHERE id=:id"), {"id": rid}
        )


# ── daily ledger ──────────────────────────────────────────────────────────────


async def record_fills(executor: Any, today: date) -> None:
    """Poll unsettled orders; a terminal order is stamped ``applied_on=today`` exactly once."""
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text(
                        "SELECT client_order_id FROM alloc_orders "
                        "WHERE applied_on IS NULL AND status <> 'submit_failed'"
                    )
                )
            )
            .mappings()
            .all()
        )
    for r in rows:
        st = await executor.get_order_state(r["client_order_id"])
        if st is None:
            continue
        terminal = st.status in TERMINAL
        async with _sessions.begin() as db:
            await db.execute(
                text(
                    "UPDATE alloc_orders SET status=:st, filled_qty=:f, filled_avg_price=:p, "
                    "applied_on=CASE WHEN :t THEN CAST(:d AS date) END, updated_at=now() "
                    "WHERE client_order_id=:c"
                ),
                {
                    "st": st.status,
                    "f": int(st.filled_qty or 0),
                    "p": st.avg_price,
                    "t": terminal,
                    "d": today,
                    "c": r["client_order_id"],
                },
            )


async def apply_todays_fills(book: Book, today: date) -> Book:
    """Fold every fill stamped with today's date into the book (rerun-safe)."""
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text(
                        "SELECT symbol, side, filled_qty, filled_avg_price FROM alloc_orders "
                        "WHERE applied_on = :d AND filled_qty > 0 AND filled_avg_price IS NOT NULL"
                    ),
                    {"d": today},
                )
            )
            .mappings()
            .all()
        )
    for r in rows:
        sign = 1 if r["side"] == "buy" else -1
        qty = int(r["filled_qty"])
        book.holdings[r["symbol"]] = book.holdings.get(r["symbol"], 0) + sign * qty
        book.cash -= sign * Decimal(qty) * Decimal(str(r["filled_avg_price"]))
    book.holdings = {k: v for k, v in book.holdings.items() if v}
    return book


async def credit_dividends(
    executor: Any, today: date, held_at_prior_close: dict[str, int]
) -> Decimal:
    """Record today's ex-date dividends on shares held at the prior close (once per ex-date)
    and return the total recorded for today (rerun-safe)."""
    syms = [s for s, q in held_at_prior_close.items() if q > 0]
    if syms:
        for dv in await executor.get_cash_dividends(syms, today, today):
            sym, rate = dv.get("symbol"), Decimal(str(dv.get("rate") or 0))
            if dv.get("ex_date") != today.isoformat() or sym not in held_at_prior_close:
                continue
            if rate <= 0:
                continue
            shares = held_at_prior_close[sym]
            async with _sessions.begin() as db:
                await db.execute(
                    text(
                        "INSERT INTO alloc_dividends (strategy, symbol, ex_date, rate, shares, "
                        "amount_usd) VALUES (:s, :sym, :d, :r, :q, :a) ON CONFLICT DO NOTHING"
                    ),
                    {
                        "s": d2.STRATEGY_ID,
                        "sym": sym,
                        "d": today,
                        "r": rate,
                        "q": shares,
                        "a": rate * shares,
                    },
                )
    async with _sessions() as db:
        total = await db.scalar(
            text(
                "SELECT coalesce(sum(amount_usd), 0) FROM alloc_dividends "
                "WHERE strategy=:s AND ex_date=:d"
            ),
            {"s": d2.STRATEGY_ID, "d": today},
        )
    return Decimal(str(total))


async def daily_ledger(executor: Any, today: date) -> Decimal:
    book = await load_book(before=today)
    held_at_prior_close = dict(book.holdings)
    dividends = await credit_dividends(executor, today, held_at_prior_close)
    book.cash += dividends
    await record_fills(executor, today)
    book = await apply_todays_fills(book, today)
    prices = await latest_prices(executor)
    mv = sum((Decimal(q) * prices[s] for s, q in book.holdings.items()), Decimal("0"))
    nav = book.cash + mv
    async with _sessions.begin() as db:
        await db.execute(
            text(
                "INSERT INTO alloc_ledger (strategy, day, holdings, cash_usd, market_value_usd, "
                "dividends_usd, nav_usd) VALUES (:s, :d, CAST(:h AS jsonb), :c, :mv, :dv, :nav) "
                "ON CONFLICT (strategy, day) DO UPDATE SET holdings=EXCLUDED.holdings, "
                "cash_usd=EXCLUDED.cash_usd, market_value_usd=EXCLUDED.market_value_usd, "
                "dividends_usd=EXCLUDED.dividends_usd, nav_usd=EXCLUDED.nav_usd"
            ),
            {
                "s": d2.STRATEGY_ID,
                "d": today,
                "h": json.dumps(book.holdings),
                "c": book.cash,
                "mv": mv,
                "dv": dividends,
                "nav": nav,
            },
        )
    metrics.allocator_last_ledger_timestamp.set(time_mod.time())
    metrics.allocator_nav_usd.set(float(nav))
    logger.info(
        "allocator_ledger day=%s holdings=%s cash=%s nav=%s dividends=%s",
        today,
        book.holdings,
        book.cash,
        nav,
        dividends,
    )
    return nav


# ── loop ──────────────────────────────────────────────────────────────────────


async def run_forever(poll_seconds: float = 30.0) -> None:
    from app.execution.alpaca import AlpacaExecutor  # noqa: PLC0415

    done: dict[str, date] = {}
    port = int(settings.ALTOGUARDA_ALLOCATOR_METRICS_PORT or 0)
    if port:
        from prometheus_client import start_http_server  # noqa: PLC0415

        start_http_server(port, addr="0.0.0.0")  # noqa: S104 — pod network only
    async with AlpacaExecutor(base_url=settings.ALPACA_BASE_URL) as ex:
        while True:
            now = datetime.now(ET)
            today = now.date()
            if not settings.ALTOGUARDA_ALLOCATOR_ENABLED:
                if done.get("disabled") != today:
                    logger.info("allocator_disabled — ALTOGUARDA_ALLOCATOR_ENABLED is false")
                    done["disabled"] = today
                await asyncio.sleep(poll_seconds)
                continue
            try:
                days = await ex.get_trading_days(
                    today - timedelta(days=10), today + timedelta(days=40)
                )
                if today in days:
                    if now.time() >= REBALANCE_AT and done.get("rebalance") != today:
                        if is_last_trading_day_of_month(today, days):
                            await rebalance(ex, today, days)
                        done["rebalance"] = today
                    if now.time() >= LEDGER_AT and done.get("ledger") != today:
                        await daily_ledger(ex, today)
                        done["ledger"] = today
            except Exception:  # noqa: BLE001 — log and retry next poll; never crash the loop
                logger.exception("allocator_cycle_failed")
                metrics.allocator_cycle_failures.inc()
            await asyncio.sleep(poll_seconds)


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run_forever())


if __name__ == "__main__":
    run()
