"""AR-001/006: replay scheduled rules-only breakouts with no dependency on an agent result."""

import argparse
import asyncio
import json
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select, text

from app.brokers import alpaca_paper as market
from app.config import settings
from app.database import async_session_factory
from app.models.strategy import StrategyActivation
from app.models.strategy_agent import AgentRun
from app.research import day_breakout
from app.research.decisions import digest
from app.services import strategy_comparison as comparison
from app.services.day_execution import floor_price
from app.services.strategy_agent import VERSION as EVENT_VERSION
from app.services.strategy_agent import selection_version


async def trade_path(symbol, start, end, stop):
    """IEX prints only; no claim about consolidated stop triggers or order status."""
    params = dict(feed="iex", sort="asc", limit=10000, start=start.isoformat(), end=end.isoformat())
    tokens = set()
    count = 0
    low = touch = last = None
    for _ in range(5):
        reply = await market.read(f"/stocks/{symbol}/trades", params, market=True)
        if reply.get("symbol") != symbol or not isinstance(reply.get("trades"), list):
            raise ValueError("INVALID_TRADE_TAPE")
        for row in reply["trades"]:
            t = market.stamp(row["t"])
            p = Decimal(market.amount(row["p"]))
            if not start <= t <= end or last and t < last or p <= 0 or row["x"] != "V":
                raise ValueError("INVALID_TRADE_TAPE")
            last = t
            if t == start:
                continue  # cannot order simultaneous quote/print
            count += 1
            low = p if low is None else min(low, p)
            if not touch and p <= stop:
                touch = t.isoformat()
        token = reply.get("next_page_token")
        if not token:
            return dict(
                state="NO_PRINTS"
                if not count
                else "PRINT_AT_OR_BELOW_STOP"
                if touch
                else "NO_OBSERVED_TOUCH",
                observedPrints=count,
                minimumIexPrintUsd=str(low) if count else None,
                firstTouchAt=touch,
            )
        if token in tokens:
            break
        tokens.add(token)
        params = params | dict(page_token=token)
    raise ValueError("INCOMPLETE_TRADE_TAPE")


async def run_signal(run, item, now, read_quotes=comparison.tape, read_path=trade_path):
    b = run.baseline
    out = dict(
        symbol=item["symbol"],
        slot=run.slot.isoformat(),
        baselineSignalId=item["signalId"],
        signalId=digest([run.id, item["signalId"]]),
    )
    if not b.get("baselineDecisionAt"):
        return out | dict(state="DECISION_TIME_UNKNOWN")
    if (
        b.get("feed") != "iex"
        or b.get("observationKind") != "ON_DEMAND"
        or b.get("strategyVersion") != day_breakout.VERSION
        or not item.get("instrumentId")
        or (b.get("universeSnapshot") or {}).get("assetIds", {}).get(item["symbol"])
        != item["instrumentId"]
    ):
        return out | dict(state="SOURCE_BINDING_UNKNOWN")
    start = datetime.fromisoformat(b["baselineDecisionAt"])
    expiry = datetime.fromisoformat(item["expiresAt"])
    horizon = start + comparison.HORIZON
    end = horizon + comparison.GRACE
    session = day_breakout.windows(start.astimezone(comparison.ET).date())
    if not session or not session[-1][0] <= start < end <= session[-1][1]:
        return out | dict(state="OUTSIDE_REGULAR_SESSION")
    if expiry <= start:
        return out | dict(state="MISSED_DECISION_WINDOW")
    if now < end:
        return out | dict(state="HORIZON_PENDING")
    try:
        cap = floor_price(item["evidence"]["ask"])
        stop = floor_price(item["evidence"]["rangeLow"])
        if not 0 < stop < cap or expiry >= horizon:
            raise ValueError("INVALID_ECONOMICS")
        entry = await read_quotes(item["symbol"], start, expiry)
        exit = await read_quotes(item["symbol"], horizon, end)
        mark = comparison.mark(start, expiry, cap, entry, exit, horizon, end)
    except (ValueError, TypeError, KeyError, ArithmeticError, HTTPException):
        return out | dict(state="INPUT_UNAVAILABLE")
    out.update(mark, stopUsd=str(stop), limitUsd=str(cap), entryExpiresAt=expiry.isoformat())
    if mark["state"] == "MODELED_CLOSED":
        try:
            out["stopPath"] = await read_path(
                item["symbol"],
                datetime.fromisoformat(mark["entryAt"]),
                datetime.fromisoformat(mark["exitAt"]),
                stop,
            )
        except (ValueError, TypeError, KeyError, ArithmeticError, HTTPException):
            out["stopPath"] = dict(state="TAPE_UNAVAILABLE")
    return out


async def audit(start, end):
    if not 0 <= (end - start).days <= 30:
        raise ValueError("Use up to 31 consecutive dates")
    lo, hi = (
        datetime.combine(d, time.min, comparison.ET) for d in (start, end + timedelta(days=1))
    )
    signals = []
    now = datetime.now(UTC)
    async with async_session_factory.begin() as db:
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        acts = (
            await db.scalars(
                select(StrategyActivation.id).where(
                    StrategyActivation.scope == settings.gate_scope,
                    StrategyActivation.actor == settings.OWNER_SUBJECT,
                    StrategyActivation.mode == "PAPER",
                    StrategyActivation.version == EVENT_VERSION,
                )
            )
        ).all()
        if len(acts) != 1:
            raise ValueError("Expected one paired shadow selection")
        q = (
            select(AgentRun)
            .where(
                AgentRun.activation == acts[0],
                selection_version() == EVENT_VERSION,
                AgentRun.scope == settings.gate_scope,
                AgentRun.slot >= lo,
                AgentRun.slot < hi,
            )
            .order_by(AgentRun.slot, AgentRun.id)
        )
        runs = 0
        async for r in await db.stream_scalars(q.execution_options(yield_per=8)):
            runs += 1
            signals.extend((r, i) for i in r.baseline["items"] if i["state"] == "CONFIRMED")
    rows = [await run_signal(r, i, now) for r, i in signals]
    return dict(
        strategyVersion=day_breakout.VERSION,
        protocol="RULES_ONLY_15M_IEX_TAPE_AUDIT_V1",
        observedAt=now.isoformat(),
        start=str(start),
        end=str(end),
        runs=runs,
        counts=dict(Counter(r["state"] for r in rows)),
        items=rows,
        qualification="INSUFFICIENT_EVIDENCE",
        protectedExecutionNetUsd=None,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("start", type=date.fromisoformat)
    p.add_argument("end", type=date.fromisoformat)
    args = p.parse_args()
    print(json.dumps(asyncio.run(audit(args.start, args.end)), indent=2))
