"""AR-001/006. Read-only, matched A/B/C decisions and development quote marks."""

import asyncio
import argparse
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
import json

from fastapi import HTTPException
from sqlalchemy import select, text
from app.config import settings
from app.database import async_session_factory
from app.models.strategy import StrategyActivation
from app.models.strategy_agent import AgentRun, Evaluation
from app.research import day_breakout
from app.research.decisions import digest
from app.services import strategy_comparison as comp
from app.services.strategy_agent import VERSION
from app.services.strategy_agent import selection_version
from scripts.strategy_forward_evidence import traced


def arm(state, at=None):
    return dict(
        selection=state,
        decisionAt=at.isoformat() if at else None,
        mark=None,
        netUsd="0" if state == "PASS" else None,
    )


def news_arm(e, r, i, sid, start, expiry):
    if not e:
        return arm("NO_RECEIPT")
    p = e.packet
    if (
        e.run != r.id
        or e.signal != sid
        or p.get("signalId") != sid
        or p.get("runId") != r.id
        or p.get("strategyVersion") != VERSION
        or p.get("evaluationId") != e.id
        or p.get("asOf") != r.baseline["asOf"]
        or e.expires != expiry
        or datetime.fromisoformat(p["expiresAt"]) != expiry
        or p.get("packetDigest") != digest({k: v for k, v in p.items() if k != "packetDigest"})
    ):
        return arm("INVALID_PACKET")
    d = e.news_review or {}
    ev = p["evidence"]
    at = e.news_ready_at
    if d.get("eligible") != len(ev):
        return arm("NEWS_UNKNOWN")
    if not ev and d.get("outcome") in {"NEWS_NONE_RETURNED", "NEWS_FILTERED_OUT"}:
        return arm("PASS", at)
    if not ev or d.get("outcome") != "NEWS_ELIGIBLE":
        return arm("NEWS_UNKNOWN")
    if not at or not start:
        return arm("TIMING_UNKNOWN")
    if at < start or any(
        datetime.fromisoformat(v["observedAt"]) > datetime.fromisoformat(p["asOf"]) for v in ev
    ):
        return arm("INVALID_CLOCK")
    return arm("TAKE" if at < expiry else "PASS", at)


async def score(r, i, e, now, read=comp.tape):
    b = r.baseline
    sid = digest([r.id, i["signalId"]])
    start = datetime.fromisoformat(b["baselineDecisionAt"]) if b.get("baselineDecisionAt") else None
    expiry = datetime.fromisoformat(i["expiresAt"])
    a = (
        arm("TAKE", start)
        if start and start < expiry
        else arm("PASS", start)
        if start
        else arm("TIMING_UNKNOWN")
    )
    n = news_arm(e, r, i, sid, start, expiry)
    if not e:
        c = arm("NO_RECEIPT")
    elif e.status in {"DISPATCHED", "QUEUED"}:
        c = arm("PENDING" if now < expiry else "PASS")
    elif e.status == "ACCEPTED" and (e.finding or {}).get("verdict") == "SUPPORTED":
        c = arm("TAKE", e.decided_at) if traced(r, i, e) else arm("INVALID_TRACE")
    else:
        c = arm("PASS", e.decided_at)
    arms = dict(A=a, B=n, C=c)
    if start and any(v["selection"] == "TAKE" for v in arms.values()):
        horizon = start + comp.HORIZON
        end = horizon + comp.GRACE
        session = day_breakout.windows(start.astimezone(comp.ET).date())
        if (
            now >= end
            and session
            and session[-1][0] <= start < expiry <= horizon < end <= session[-1][1]
        ):
            try:
                entry = await read(i["symbol"], start, expiry)
                exit = await read(i["symbol"], horizon, end)
                for v in arms.values():
                    if v["selection"] != "TAKE":
                        continue
                    mark = comp.mark(
                        datetime.fromisoformat(v["decisionAt"]),
                        expiry,
                        Decimal(i["evidence"]["ask"]),
                        entry,
                        exit,
                        horizon,
                        end,
                    )
                    v.update(
                        mark=mark,
                        netUsd=mark.get(
                            "netPnlUsd", "0" if mark["state"] == "MISSED_LIMIT" else None
                        ),
                    )
            except (ValueError, KeyError, TypeError, ArithmeticError, HTTPException):
                for v in arms.values():
                    if v["selection"] == "TAKE":
                        v.update(mark=dict(state="TAPE_UNAVAILABLE"), netUsd=None)
    return dict(
        slot=r.slot.isoformat(),
        runId=r.id,
        signalId=sid,
        baselineSignalId=i["signalId"],
        symbol=i["symbol"],
        expiry=expiry.isoformat(),
        newsReview=e.news_review if e else None,
        newsReadyAt=e.news_ready_at if e else None,
        agentStatus=e.status if e else None,
        agentReason=e.reason if e else None,
        claimed=e.claimed if e else False,
        claimedAt=e.claimed_at if e else None,
        decidedAt=e.decided_at if e else None,
        packetDigest=e.packet["packetDigest"] if e else None,
        modelVersion=e.packet["modelVersion"] if e else None,
        promptVersion=e.packet["promptVersion"] if e else None,
        citations=(e.finding or {}).get("evidenceRefs", []) if e else [],
        arms=arms,
    )


def differences(rows):
    out = {}
    for left, right in [("B", "A"), ("C", "B"), ("C", "A")]:
        total = Decimal(0)
        known = avoided = missed = 0
        for row in rows:
            l, r = (row["arms"][k] for k in (left, right))
            if None in (l["netUsd"], r["netUsd"]):
                continue
            delta = Decimal(l["netUsd"]) - Decimal(r["netUsd"])
            known += 1
            total += delta
            if l["selection"] == "PASS" and r["selection"] == "TAKE":
                avoided += int(delta > 0)
                missed += int(delta < 0)
        out[left + "-" + right] = dict(
            resolved=known,
            unknown=len(rows) - known,
            avoidedLosses=avoided,
            missedWinners=missed,
            resolvedOnlyNetDifferenceUsd=str(total) if known else None,
        )
    return out


async def audit(first, last):
    if not 0 <= (last - first).days <= 30:
        raise ValueError("Use at most 31 dates")
    lo, hi = (datetime.combine(d, time.min, comp.ET) for d in (first, last + timedelta(days=1)))
    work = []
    async with async_session_factory.begin() as db:
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        acts = (
            await db.scalars(
                select(StrategyActivation.id).where(
                    StrategyActivation.scope == settings.gate_scope,
                    StrategyActivation.actor == settings.OWNER_SUBJECT,
                    StrategyActivation.mode == "PAPER",
                    StrategyActivation.version == VERSION,
                )
            )
        ).all()
        if len(acts) != 1:
            raise ValueError("Expected one paired shadow selection")
        match = [
            selection_version() == VERSION,
            AgentRun.scope == settings.gate_scope,
            AgentRun.activation == acts[0],
            AgentRun.slot >= lo,
            AgentRun.slot < hi,
        ]
        jobs = {
            e.signal: e
            for e in (
                await db.scalars(
                    select(Evaluation).join(AgentRun, AgentRun.id == Evaluation.run).where(*match)
                )
            ).all()
        }
        runs = 0
        async for r in await db.stream_scalars(
            select(AgentRun)
            .where(*match)
            .order_by(AgentRun.slot, AgentRun.id)
            .execution_options(yield_per=8)
        ):
            runs += 1
            for i in r.baseline["items"]:
                if i["state"] == "CONFIRMED":
                    work.append((r, i, jobs.get(digest([r.id, i["signalId"]]))))
    now = datetime.now(UTC)
    rows = [await score(*w, now) for w in work]
    return dict(
        protocol="STRATEGY_SELECTION_ABC_V1",
        first=str(first),
        last=str(last),
        asOf=now,
        runs=runs,
        rows=rows,
        paired=differences(rows),
        inferenceCostUsd=None,
        portfolioReturn=None,
        evidence="DEVELOPMENT_ONE_SHARE_QUOTE_MARK",
        release="RESEARCH_ONLY",
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ["start", "end"]:
        p.add_argument(name, type=date.fromisoformat)
    args = p.parse_args()
    print(
        json.dumps(
            asyncio.run(audit(args.start, args.end)), default=lambda x: x.isoformat(), indent=2
        )
    )
