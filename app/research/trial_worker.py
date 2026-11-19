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
from app.research.decisions import Frozen, Trading
from app.research.nautilus_replay import Tick, run
from app.services.session_scan import VERSION
from app.services.trial_registry import read_dataset


class Sample(Frozen):
    packet: Trading
    ticks: list[Tick] = Field(min_length=1, max_length=10000)


def report(job):
    from app.research.decisions import POLICY, digest

    if (
        job.terms["parameterDigest"] != digest(POLICY["PEAD"])
        or job.terms["strategyVersion"] != VERSION
    ):
        raise ValueError("Registered policy no longer available")
    sample = Sample.model_validate_json(read_dataset(job.terms["datasetDigest"]))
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
        if job:
            try:
                job.trace, job.report = await run_in_threadpool(report, job)
                job.state = "COMPLETE"
            except Exception:
                job.state = "FAILED"
                raise_after_commit = True
            else:
                raise_after_commit = False
        else:
            return
    if raise_after_commit:
        raise RuntimeError("Trial failed; inspect the registered data and policy digests")


if __name__ == "__main__":
    asyncio.run(process_one())
