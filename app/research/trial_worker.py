"""Process one queued development trial per invocation, in a broker-free worker."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

from pydantic import Field
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.database import async_session_factory
from app.models.backtest import ResearchTrial
from app.research.decisions import Frozen, Trading, evaluate
from app.research.nautilus_replay import Tick, run
from app.services.session_scan import VERSION
from app.services.trial_registry import read_dataset


class Sample(Frozen):
    packet: Trading
    ticks: list[Tick] = Field(min_length=1, max_length=10000)


class Cohort(Frozen):
    samples: list[Sample] = Field(min_length=1, max_length=512)


def window_report(job, raw):
    from datetime import date
    from itertools import groupby
    from zoneinfo import ZoneInfo

    from app.research.nautilus_replay import nanos

    w = job.terms["registration"]
    cohort = Cohort.model_validate_json(raw)
    tz = ZoneInfo("America/New_York")
    start, end = date.fromisoformat(w["start"]), date.fromisoformat(w["end"])
    ordered = sorted(cohort.samples, key=lambda s: (s.packet.asOf, s.packet.instrument))
    seen = set()
    for s in ordered:
        p = s.packet
        if (
            not start <= p.asOf.astimezone(tz).date() <= end
            or not start <= s.ticks[-1].at.astimezone(tz).date() <= end
            or s.ticks[0].at != p.asOf
            or any(a.at >= b.at for a, b in zip(s.ticks, s.ticks[1:]))
            or (p.instrument, p.releaseAt) in seen
        ):
            raise ValueError("Duplicate event or outcome crosses its registered window")
        seen.add((p.instrument, p.releaseAt))
    # Single funded account, fixed initial capital; simulate at most one occupied slot.
    # Reject deposits/top-ups disguised as independent initial balances.
    first = ordered[0].packet.book
    capital = (first.ref, first.equity, first.settledUnreservedCash, first.householdEquity)
    net = Decimal(0)
    fees = Decimal(0)
    rs = []
    signals = 0
    closed = 0
    busy_until = -1
    open_position = False
    log = []
    for at, group in groupby(ordered, key=lambda s: s.packet.asOf):
        candidates = []
        for s in group:
            p = s.packet
            b = p.book
            if (b.ref, b.equity, b.settledUnreservedCash, b.householdEquity) != capital:
                raise ValueError("Different funding books in one study window")
            # A later candidate must not see an earlier trade's future P&L.
            unavailable = open_position or nanos(at) <= busy_until
            delta = Decimal(0) if unavailable else net
            adjusted = b.model_copy(
                update={
                    k: format(max(Decimal(0), Decimal(getattr(b, k)) + delta), "f")
                    for k in ("equity", "householdEquity", "settledUnreservedCash")
                }
            )
            packet = p.model_copy(update={"book": adjusted})
            verdict = evaluate(packet)["result"]
            if verdict.get("evidence", {}).get("conditions") and all(
                verdict["evidence"]["conditions"].values()
            ):
                signals += 1
            if verdict["outcome"] != "SIZED_SCENARIO" or unavailable:
                log.append(
                    dict(
                        instrument=p.instrument,
                        at=at.isoformat(),
                        status="CAPACITY_OCCUPIED" if unavailable else verdict["outcome"],
                    )
                )
            else:
                candidates.append((Decimal(verdict["evidence"]["sue"]), packet, s.ticks))
        if not candidates:
            continue
        candidates.sort(key=lambda x: (-x[0], x[1].instrument))
        _, p, ticks = candidates[0]
        for _, loser, _ in candidates[1:]:
            log.append(
                dict(instrument=loser.instrument, at=at.isoformat(), status="CAPACITY_EXCLUDED")
            )
        sim = run(p, ticks)
        # Keep the slot until the end of the entry day even if a partial exits earlier:
        # the unfilled remainder of a DAY order can still be open.
        busy_until = max(
            nanos(p.nextCloseAt), max((int(f["atNs"]) for f in sim["fills"]), default=-1)
        )
        open_position = Decimal(sim["endingUnits"]) != 0
        log.append(
            dict(
                instrument=p.instrument,
                at=at.isoformat(),
                status="SIMULATED",
                fills=sim["fills"],
                endingUnits=sim["endingUnits"],
                netRealizedUsd=sim["netRealizedUsd"],
            )
        )
        if sim["netRealizedUsd"] is not None:
            pnl = Decimal(sim["netRealizedUsd"])
            net += pnl
            closed += 1
            fees += sum(Decimal(f["feeUsd"]) for f in sim["fills"])
            risk = Decimal(sim["decision"]["result"]["evidence"]["entryLimit"]) - Decimal(
                sim["decision"]["result"]["evidence"]["stop"]
            )
            filled = sum(Decimal(f["units"]) for f in sim["fills"] if f["side"] == "BUY")
            rs.append(pnl / (risk * filled))
    kind = {
        "DEVELOPMENT": "DEVELOPMENT",
        "WALK_FORWARD": "VALIDATION",
        "LOCKED_HOLDOUT": "HOLDOUT",
    }[w["phase"]]
    threshold = 100 if kind == "DEVELOPMENT" else 30
    gates = [
        dict(
            name="closed_trades",
            population=kind,
            value=str(closed),
            unit="trades",
            comparator="GE",
            threshold=str(threshold),
            status="PASS" if closed >= threshold else "FAIL",
        )
    ]
    expectancy = format((sum(rs) / len(rs)).quantize(Decimal("1e-18")), "f") if rs else None
    trace = dict(studyDigest=w["studyDigest"], events=log)
    result = dict(
        reportId=job.id,
        strategyVersion=VERSION,
        datasetDigest=job.terms["datasetDigest"],
        parameterDigest=job.terms["parameterDigest"],
        trialRegistryId=job.registry_id,
        generatedAt=datetime.now(UTC).isoformat(),
        lockedHoldout=kind == "HOLDOUT",
        gates=gates,
        costAssumptions=[
            "Simulated bid/ask execution; per-order fees; fixed one-slot cash account."
        ],
        warnings=["UNQUALIFIED_ARCHIVE", "NO_PROMOTION_EVIDENCE"]
        + (["OPEN_POSITION_AT_END"] if open_position else []),
        benchmark="SPY",
        evidenceRefs=[w["studyDigest"], job.terms["datasetDigest"]],
        dataSources=[w["sourceEvidenceRef"]],
        sensitivity=[],
        assignedStatus="INSUFFICIENT_DATA" if closed < threshold else "RESEARCH_ONLY",
        windows=[
            dict(
                kind=kind,
                start=w["start"],
                end=w["end"],
                events=len(ordered),
                signals=signals,
                trades=closed,
                grossPnlUsd=format(net + fees, "f")
                if closed >= threshold and not open_position
                else None,
                netPnlUsd=format(net, "f") if closed >= threshold and not open_position else None,
                netExpectancyR=expectancy if closed >= threshold and not open_position else None,
                confidenceInterval95R=None,
            )
        ],
    )
    return trace, result


def report(job):
    from app.research import sec_study, sec_yoy
    from app.research.decisions import POLICY, digest

    if job.terms["strategyVersion"] == sec_yoy.VERSION:
        sec_yoy.check_research_window(job.terms)
        from app.research import sec_portfolio
        if job.terms["parameterDigest"]==digest(sec_portfolio.POLICY):
            return sec_portfolio.report(job,read_dataset(job.terms["datasetDigest"]))
        if job.terms["parameterDigest"] != digest(sec_yoy.EVENT_POLICY):
            raise ValueError("Registered SEC study policy mismatch")
        return sec_study.report(job, read_dataset(job.terms["datasetDigest"]))

    if (
        job.terms["parameterDigest"] != digest(POLICY["PEAD"])
        or job.terms["strategyVersion"] != VERSION
    ):
        raise ValueError("Registered policy no longer available")
    raw = read_dataset(job.terms["datasetDigest"])
    if "registration" in job.terms:
        return window_report(job, raw)
    sample = Sample.model_validate_json(raw)
    sim = run(sample.packet, sample.ticks)
    net = sim["netRealizedUsd"]
    fees = sum(Decimal(f["feeUsd"]) for f in sim["fills"])
    return sim, dict(
        reportId=job.id,
        strategyVersion=VERSION,
        datasetDigest=job.terms["datasetDigest"],
        parameterDigest=job.terms["parameterDigest"],
        trialRegistryId=job.registry_id,
        generatedAt=datetime.now(UTC).isoformat(),
        lockedHoldout=False,
        gates=[],
        costAssumptions=["Displayed bid/ask; configured per-order fees."],
        warnings=["SINGLE_EVENT_DEVELOPMENT", "NO_PROMOTION_EVIDENCE"],
        benchmark="SPY",
        evidenceRefs=[job.terms["datasetDigest"], sim["decision"]["inputDigest"]],
        dataSources=[sample.packet.sourceRef],
        sensitivity=[],
        assignedStatus="RESEARCH_ONLY",
        windows=[
            dict(
                kind="DEVELOPMENT",
                start=sample.packet.bars[0].opensAt.date().isoformat(),
                end=sample.ticks[-1].at.date().isoformat(),
                events=1,
                signals=int(
                    sim["decision"]["result"]["outcome"] in {"SETUP_ONLY", "SIZED_SCENARIO"}
                ),
                trades=int(net is not None),
                grossPnlUsd=format(Decimal(net) + fees, "f") if net is not None else None,
                netPnlUsd=net,
                netExpectancyR=None,
                confidenceInterval95R=None,
            )
        ],
    )


async def process_one():
    if settings.ALPACA_KEY_ID or settings.ALPACA_SECRET_KEY:
        raise RuntimeError("Run the research worker without broker credentials")
    async with async_session_factory.begin() as db:
        job = await db.scalar(
            select(ResearchTrial)
            .where(
                ResearchTrial.scope == settings.gate_scope,
                ResearchTrial.mode == settings.TRADING_MODE.value,
                ResearchTrial.state == "QUEUED",
            )
            .order_by(ResearchTrial.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not job:
            return
        from types import SimpleNamespace

        packet = SimpleNamespace(id=job.id, terms=job.terms, registry_id=job.registry_id)
        job.state = "RUNNING"
    # Commit consumption first. A crash never reopens a holdout automatically.
    try:
        trace, result = await run_in_threadpool(report, packet)
    except Exception:
        trace = result = None
    async with async_session_factory.begin() as db:
        job = await db.get(ResearchTrial, packet.id, with_for_update=True)
        if job.state != "RUNNING":
            raise RuntimeError("Trial claim changed")
        job.trace, job.report = trace, result
        job.state = "COMPLETE" if result else "FAILED"
    if not result:
        raise RuntimeError("Trial failed; inspect the registered data and policy digests")


if __name__ == "__main__":
    asyncio.run(process_one())
