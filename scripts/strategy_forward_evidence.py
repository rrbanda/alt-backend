"""AR-001/006. Read-only audit of stored scheduled signals; no provider/model calls."""

import argparse
import asyncio
import json
import os
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pandas_market_calendars as calendars
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select, text

from app.config import settings
from app.database import async_session_factory
from app.models.strategy import StrategyActivation
from app.models.strategy_agent import AgentRun, Evaluation
from app.research.decisions import digest
from app.services.strategy_agent import POLICY as EVENT, PROMPT_VERSION, VERSION
from app.services.strategy_agent import selection_version
from app.services.strategy_comparison import CENT, ET, GRACE, HORIZON, POLICY


def traced(run, item, evaluation):
    """Join the *original* run/packet/finding by identity, digest and decision time."""
    if evaluation is None or not run.baseline.get("baselineDecisionAt"):
        return False
    e = evaluation
    p = e.packet
    sid = digest([run.id, item["signalId"]])
    refs = set((e.finding or {}).get("evidenceRefs", []))
    return bool(
        run.baseline.get("observationKind") == "ON_DEMAND"
        and item["state"] == "CONFIRMED"
        and e.status == "ACCEPTED"
        and e.claimed
        and (e.finding or {}).get("verdict") == "SUPPORTED"
        and e.run == p["runId"] == run.id
        and e.signal == p["signalId"] == sid
        and e.id == p["evaluationId"] == digest([run.id, sid, EVENT])
        and p["packetDigest"] == digest({k: v for k, v in p.items() if k != "packetDigest"})
        and (p["strategyVersion"], p["policyVersion"], p["promptVersion"])
        == (VERSION, EVENT, PROMPT_VERSION)
        and p["modelVersion"] not in ("", "UNCONFIGURED")
        and refs
        and refs <= {x["ref"] for x in p["evidence"]}
        and all(
            datetime.fromisoformat(x["observedAt"]) <= datetime.fromisoformat(p["asOf"])
            for x in p["evidence"]
        )
        and datetime.fromisoformat(p["asOf"]) == datetime.fromisoformat(run.baseline["asOf"])
        and e.decided_at is not None
        and datetime.fromisoformat(p["asOf"])
        <= datetime.fromisoformat(run.baseline["baselineDecisionAt"])
        <= e.decided_at
        < e.expires
        == datetime.fromisoformat(item["expiresAt"])
        == datetime.fromisoformat(p["expiresAt"])
    )


def modeled(arm, decision, expires, horizon, cap):
    """Unknown is never zero. Zero is valid only for an explicitly unentered arm."""
    state = arm.get("state")
    if state in {"NOT_SELECTED", "MISSED_LIMIT", "MISSED_DECISION_WINDOW"}:
        return Decimal(0)
    if state != "MODELED_CLOSED" or not decision:
        return None
    price, exit_price, fees, net = (
        Decimal(arm[k]) for k in ("entryUsd", "exitUsd", "roundTripFeesUsd", "netPnlUsd")
    )
    if not (
        decision < datetime.fromisoformat(arm["entryAt"]) < expires
        and horizon <= datetime.fromisoformat(arm["exitAt"]) < horizon + GRACE
        and 0 < price == Decimal(arm["entryAsk"]) + CENT <= cap
        and 0 < exit_price == Decimal(arm["exitBid"]) - CENT
        and fees == 2 * CENT
        and exit_price - price - fees == net
    ):
        raise ValueError("INCONSISTENT_MODELED_OUTCOME")
    return net


async def audit(db, start, end, now):
    sched = calendars.get_calendar("NYSE").schedule(start_date=start, end_date=end)
    expected = {
        op.to_pydatetime() + timedelta(minutes=i)
        for op, cl in zip(sched.market_open, sched.market_close, strict=True)
        for i in range(16, int((cl - op).total_seconds() // 60) - 15)
        if op.to_pydatetime() + timedelta(minutes=i + 1) <= now
    }
    acts = (
        await db.scalars(
            select(StrategyActivation).where(
                StrategyActivation.scope == settings.gate_scope,
                StrategyActivation.actor == settings.OWNER_SUBJECT,
                StrategyActivation.mode == "PAPER",
                StrategyActivation.version == VERSION,
            )
        )
    ).all()
    if len(acts) != 1:
        raise ValueError("Expected exactly one matching shadow account selection")
    act = acts[0]
    lo = datetime.combine(start, datetime.min.time(), ET)
    hi = datetime.combine(end + timedelta(days=1), datetime.min.time(), ET)
    match = [
        selection_version() == VERSION,
        AgentRun.scope == act.scope,
        AgentRun.activation == act.id,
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
    runs = await db.stream_scalars(
        select(AgentRun)
        .where(*match)
        .order_by(AgentRun.slot, AgentRun.id)
        .execution_options(yield_per=10)
    )
    observed = set()
    counts = Counter()
    states = Counter()
    daily = {}
    first = None
    first_timed = None
    ids = []
    unresolved = 0
    delta = Decimal(0)
    usable = Counter()
    async for r in runs:
        counts["runs"] += 1
        baseline = r.baseline
        measured = baseline.get("baselineDecisionAt")
        if measured:
            observed.add(r.slot)
            counts["timedRuns"] += 1
        for i in baseline["items"]:
            if measured and r.slot in expected:
                usable["requiredObservations"] += 1
                usable["unavailable"] += int(i["state"] == "UNAVAILABLE")
            if i["state"] != "CONFIRMED":
                continue
            sid = digest([r.id, i["signalId"]])
            e = jobs.get(sid)
            counts["breakouts"] += 1
            if not measured:
                counts["legacyUntimed"] += 1
                continue
            ids.append(sid)
            if first_timed is None:
                first_timed = dict(
                    runId=r.id,
                    signalId=sid,
                    baselineSignalId=i["signalId"],
                    symbol=i["symbol"],
                    baselineDecisionAt=measured,
                    expiresAt=i["expiresAt"],
                    reason=e.reason or e.status if e else "EVALUATION_MISSING",
                    outcome=e.comparison if e else None,
                )
            states[e.reason or e.status if e else "EVALUATION_MISSING"] += 1
            ok = traced(r, i, e)
            if ok:
                counts["verifiedTimelySupported"] += 1
                if first is None:
                    first = dict(
                        runId=r.id,
                        signalId=sid,
                        baselineSignalId=i["signalId"],
                        symbol=i["symbol"],
                        model=e.packet["modelVersion"],
                        packetDigest=e.packet["packetDigest"],
                        evidenceRefs=e.finding["evidenceRefs"],
                        asOf=baseline["asOf"],
                        baselineDecisionAt=measured,
                        acceptedAt=e.decided_at.isoformat(),
                        expiresAt=e.expires.isoformat(),
                        outcome=e.comparison,
                    )
            obs = e.comparison if e else None
            if (
                not obs
                or obs.get("protocol") != POLICY
                or (e.finding or {}).get("verdict") == "SUPPORTED"
                and not ok
            ):
                unresolved += 1
                continue
            decision = datetime.fromisoformat(measured)
            horizon = decision + HORIZON
            if (
                datetime.fromisoformat(obs["horizonAt"]) != horizon
                or datetime.fromisoformat(obs["measuredAt"]) < horizon + GRACE
            ):
                raise ValueError("INVALID_MEASUREMENT_TIME")
            cap = Decimal(i["evidence"]["ask"])
            if (
                obs["baseline"]["state"] == "NOT_SELECTED"
                or (obs["hermes"]["state"] == "NOT_SELECTED") == ok
            ):
                raise ValueError("INCONSISTENT_ARM_SELECTION")
            b = modeled(obs["baseline"], decision, e.expires, horizon, cap)
            h = modeled(obs["hermes"], e.decided_at, e.expires, horizon, cap)
            if b is None or h is None:
                unresolved += 1
                continue
            counts["resolvedPairs"] += 1
            counts["baselineCloses"] += int(obs["baseline"]["state"] == "MODELED_CLOSED")
            counts["hermesCloses"] += int(obs["hermes"]["state"] == "MODELED_CLOSED")
            change = h - b
            delta += change
            d = r.slot.astimezone(ET).date().isoformat()
            daily[d] = daily.get(d, Decimal(0)) + change
    return dict(
        protocol=POLICY,
        start=start.isoformat(),
        end=end.isoformat(),
        observedAt=now.isoformat(),
        runs=counts["runs"],
        timedRuns=counts["timedRuns"],
        expectedCompletedDecisionMinutes=len(expected),
        observedTimedDecisionMinutes=len(expected & observed),
        missingDecisionMinutes=len(expected - observed),
        observedSymbolCoverage=dict(usable),
        breakouts=counts["breakouts"],
        legacyUntimed=counts["legacyUntimed"],
        timedBreakouts=len(ids),
        reasonCounts=dict(states),
        verifiedTimelySupported=counts["verifiedTimelySupported"],
        firstTimelyTrace=first,
        firstTimedBreakout=first_timed,
        resolvedPairs=counts["resolvedPairs"],
        unresolvedPairs=unresolved,
        baselineModeledCloses=counts["baselineCloses"],
        hermesModeledCloses=counts["hermesCloses"],
        resolvedOnlyIncrementalNetUsd=str(delta) if counts["resolvedPairs"] else None,
        dailyResolvedOnlyNetDifferenceUsd={k: str(v) for k, v in daily.items()},
        signalSetDigest=digest(ids),
        assessment="DEVELOPMENT_EVIDENCE_ONLY",
        qualification="RESEARCH_ONLY",
    )


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("start", type=date.fromisoformat)
    p.add_argument("end", type=date.fromisoformat)
    p.add_argument("--output-dir", type=Path)
    args = p.parse_args()
    if args.end < args.start or (args.end - args.start).days > 30:
        p.error("Use an inclusive range of up to 31 dates")
    async with async_session_factory.begin() as db:
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        result = await audit(db, args.start, args.end, datetime.now(UTC))
    raw = json.dumps(jsonable_encoder(result), sort_keys=True, indent=2).encode()
    if args.output_dir:
        args.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = args.output_dir / (sha256(raw).hexdigest() + ".json")
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(raw)
    print(raw.decode())


if __name__ == "__main__":
    asyncio.run(main())
