"""AR-001/006: scheduled read-only Alpaca Basic opening observer."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pandas_market_calendars as calendars
from fastapi import HTTPException
from sqlalchemy import select

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.opening import BasicObservation, OpeningJob
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.research.sec_basic_entry import BASIC_VERSION, observe_detail, window
from app.research.sec_portfolio import Daily, terms
from app.services.sec_sessions import entry_window
from app.services.strategy_execution_policy import ProtectedEntry


async def sample(account, symbol, session):
    await paper.verify_account(account)
    asset = await paper.read("/assets/" + symbol)
    primary = {"NYSE": "N", "NASDAQ": "Q"}.get(asset.get("exchange"))
    if asset.get("symbol") != symbol or not primary:
        return "ASSET_MISMATCH"
    start = session[0]
    prior = (
        calendars.get_calendar("NYSE")
        .schedule(
            start_date=start.date() - timedelta(days=110), end_date=start.date() - timedelta(days=1)
        )
        .tail(61)
    )
    bars = await paper.read(
        f"/stocks/{symbol}/bars",
        dict(
            start=prior.market_open.iloc[0].normalize().isoformat(),
            end=prior.market_close.iloc[-1].isoformat(),
            asof=start.date().isoformat(),
            limit=1000,
            timeframe="1Day",
            adjustment="raw",
            feed="sip",
            sort="asc",
        ),
        market=True,
    )
    rows = bars.get("bars") or []
    if (
        bars.get("symbol") != symbol
        or "next_page_token" not in bars
        or bars["next_page_token"] is not None
        or [b["t"][:10] for b in rows] != [str(d.date()) for d in prior.index]
    ):
        return "WARMUP_BARS_INCOMPLETE"
    bound, stop = terms(
        SimpleNamespace(
            warmup=[
                Daily(session=b["t"][:10], high=str(b["h"]), low=str(b["l"]), close=str(b["c"]))
                for b in rows
            ]
        )
    )
    result = await observe_detail(
        account, asset["id"], symbol, primary, session, ProtectedEntry(bound, stop)
    )
    if isinstance(result, dict):
        result["primary"] = primary
    return result


async def process(sessions, job_id):
    async with sessions() as db:
        j = await db.get(OpeningJob, job_id)
        r = await db.get(ActivationRun, j.run_id)
        a = await db.get(StrategyActivation, r.activation_id)
        b = await db.get(DeskScan, r.scan_id)
        acct = await db.get(Account, a.account_id)
        valid = (
            a.active
            and a.scope == settings.gate_scope == j.scope == b.scope
            and a.actor == settings.OWNER_SUBJECT
            and a.mode == b.mode == "PAPER"
            and a.version == r.version == BASIC_VERSION
            and a.revision == r.revision
            and acct
            and acct.scope == a.scope
        )
        session = entry_window(r.session)
        match = [s for s in b.selections if s["signalId"] == j.signal]
        valid = valid and len(match) == 1 and window(session) == (j.due, j.deadline)
        now = datetime.now(UTC)
        if now < j.due:
            return
    if not valid:
        result = "ACTIVATION_OR_SESSION_CHANGED"
    elif now >= j.deadline:
        result = "BASIC_WINDOW_MISSED"
    else:
        try:
            result = await sample(acct, match[0]["symbol"], session)
        except HTTPException as e:
            result = (
                e.detail.get("error", "BROKER_READ_FAILED")
                if isinstance(e.detail, dict)
                else "BROKER_READ_FAILED"
            )
        except (KeyError, ValueError, TypeError, ArithmeticError):
            result = "BASIC_DATA_INVALID"
    if result == "IEX_QUOTE_UNAVAILABLE" and datetime.now(UTC) < j.deadline:
        return  # the first IEX update may not have occurred yet
    async with sessions.begin() as db:
        record = await db.get(BasicObservation, job_id, with_for_update=True)
        if record.outcome is not None:
            return
        active = await db.get(StrategyActivation, r.activation_id, with_for_update=True)
        run = await db.get(ActivationRun, j.run_id, with_for_update=True)
        if not active.active or active.revision != run.revision:
            result = "ACTIVATION_CHANGED"
        outcome = result if isinstance(result, dict) else dict(state=result)
        record.outcome = outcome
        run.result = run.result | dict(
            orderDecisions=[
                d
                | dict(
                    reasonCodes=list(
                        dict.fromkeys([*d["reasonCodes"], "BASIC_CHECK:" + outcome["state"]])
                    )
                )
                if (d["signalId"], d["eventKey"]) == (j.signal, j.event)
                else d
                for d in run.result["orderDecisions"]
            ]
        )


async def cycle(sessions):
    now = datetime.now(UTC)
    async with sessions() as db:
        ids = (
            await db.scalars(
                select(OpeningJob.id)
                .join(BasicObservation)
                .where(
                    OpeningJob.scope == settings.gate_scope,
                    OpeningJob.due <= now,
                    BasicObservation.outcome.is_(None),
                )
                .order_by((OpeningJob.deadline > now).desc(), OpeningJob.due, OpeningJob.id)
                .limit(128)
            )
        ).all()
    for job_id in ids:
        await process(sessions, job_id)


async def run(once=False):
    if not settings.BASIC_OBSERVER_ENABLED:
        return
    if (
        settings.BOT_MODE != "DISABLED"
        or settings.ENVIRONMENT != "paper"
        or settings.TRADING_MODE != "PAPER"
        or not settings.INSTALLATION_ID
        or not settings.OWNER_SUBJECT
    ):
        raise RuntimeError("Paper read profile required")
    while True:
        await cycle(async_session_factory)
        if once:
            return
        await asyncio.sleep(settings.POSTFILL_POLL_SECONDS)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--once", action="store_true")
    asyncio.run(run(p.parse_args().once))
