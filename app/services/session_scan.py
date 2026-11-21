"""Market-only PEAD archive intake. No account terms or authority come from a data file."""

from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import Field, ValidationError
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.models.strategy import DeskScan
from app.research import sec_yoy
from app.research.decisions import Frozen, MarketEvent, Ref, digest, setup

ID = "STRAT-001-PEAD"
VERSION = "STRAT-001-PEAD.reference-v1"
MOMENTUM = "ALT-MOM-01.1.0.0"
ET = ZoneInfo("America/New_York")
REGISTRY = dict(
    strategyId=ID,
    version=VERSION,
    name="Post-earnings announcement drift",
    status="RESEARCH_ONLY",
    evidenceId=None,
)


class ScanRequest(Frozen):
    strategyVersion: Ref
    session: date


class Prepare(Frozen):
    accountId: Ref
    signalRevision: int = Field(strict=True, ge=1)


class Event(MarketEvent):
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")
    comparableBasis: bool
    eligibleCommonEquity: bool


class Batch(Frozen):
    source: Ref
    evidenceClass: Literal["PROVIDER_ARCHIVE", "TEST_FIXTURE"]
    session: date
    universeComplete: bool
    events: list[Event] = Field(max_length=2000)


def load(day):
    if not settings.PEAD_SCAN_ARCHIVE:
        raise HTTPException(503, {"error": "EARNINGS_ARCHIVE_NOT_CONFIGURED"})
    try:
        with (Path(settings.PEAD_SCAN_ARCHIVE) / f"{day.isoformat()}.json").open("rb") as f:
            raw = f.read(32 * 1024 * 1024 + 1)
        if len(raw) > 32 * 1024 * 1024:
            raise ValueError()
        batch = Batch.model_validate_json(raw)
        if day > datetime.now(ET).date():
            raise ValueError()
        if batch.session != day or len({e.instrument for e in batch.events}) != len(batch.events):
            raise ValueError()
        if batch.evidenceClass == "TEST_FIXTURE" and settings.ENVIRONMENT != "test":
            raise ValueError()
        if any(
            e.asOf.astimezone(ET).date() != day
            or e.asOf > datetime.now(UTC)
            or e.bars[-1].closesAt.astimezone(ET).date() != day
            for e in batch.events
        ):
            raise ValueError()
        return batch, sha256(raw).hexdigest()
    except FileNotFoundError:
        raise HTTPException(503, {"error": "SESSION_EXPORT_MISSING"}) from None
    except (OSError, ValueError, ValidationError):
        raise HTTPException(422, {"error": "INVALID_SESSION_EXPORT"}) from None


def metric(value):
    if value is None:
        return None
    # UI decimal precision. Rule evaluation uses full precision.
    return format(Decimal(value).quantize(Decimal("0.000000000000000001")), "f")


def evaluate_batch(batch, snapshot, scope, mode):
    selections = []
    evidence = {}
    incomplete = not batch.universeComplete
    with localcontext() as ctx:
        ctx.prec = 80
        for event in sorted(batch.events, key=lambda e: e.instrument):
            result = setup(event)
            ev = result["evidence"]
            flags = ev.get("conditions", {})
            reasons = list(result.get("reasons", []))
            if not event.comparableBasis:
                reasons.append("EPS_BASIS_UNVERIFIED")
            if not event.eligibleCommonEquity:
                reasons.append("OUTSIDE_EQUITY_UNIVERSE")
            if any(
                r not in {"SIGNAL_FAILED", "UNIVERSE_FILTER", "OUTSIDE_EQUITY_UNIVERSE"}
                for r in reasons
            ):
                incomplete = True
            if reasons:
                continue
            sid = digest([scope, mode, VERSION, snapshot, event.instrument])
            refs = [event.sourceRef, snapshot, "event:"+digest([VERSION,event.instrument,event.releaseAt.astimezone(UTC).isoformat()])]
            ref = ev["referenceClose"]
            close = event.bars[-1].close
            conditions = [
                ("earnings_surprise", ev["sue"], "standard_deviations", "GT", "0"),
                ("day0_reaction", event.bars[-3].close, "USD", "GT", ref),
                (
                    "confirmation_closes",
                    min((b.close for b in event.bars[-3:]), key=Decimal),
                    "USD",
                    "GT",
                    ref,
                ),
                ("final_sma50", close, "USD", "GT", ev["sma50"]),
                ("relative_return", ev["stockReturn"], "fraction", "GT", ev["benchmarkReturn"]),
            ]
            evidence[sid] = dict(
                signalId=sid,
                snapshotId=snapshot,
                strategyVersion=VERSION,
                observedAt=event.asOf.isoformat(),
                conditions=[
                    dict(
                        name=n,
                        measuredValue=metric(v),
                        unit=u,
                        comparator=c,
                        threshold=metric(t),
                        result="PASS" if flags[n] else "FAIL",
                        evidenceRefs=refs,
                    )
                    for n, v, u, c, t in conditions
                ],
                vetoes=["RESEARCH_ONLY"],
                citations=refs,
                commentary=f"{batch.evidenceClass}: {batch.source}. No execution grant.",
            )
            selections.append(
                dict(
                    signalId=sid,
                    instrumentId=event.instrument,
                    symbol=event.symbol,
                    previousStage=None,
                    stage="MATCHED",
                    eligibility="RESEARCH_ONLY",
                    reasonCodes=[batch.evidenceClass, "STRATEGY_NOT_QUALIFIED"],
                    orderStatus="UNKNOWN",
                    ticketId=None,
                    orderId=None,
                    positionId=None,
                )
            )
    return selections, evidence, incomplete


async def scan(db, user, body):
    mode = settings.TRADING_MODE.value
    if body.strategyVersion in {sec_yoy.VERSION,sec_yoy.BASIC_VERSION}:
        from app.services.sec_feed import scan_payload
        payload=await scan_payload(db,user.scope,mode,body.session)
        selections, evidence, count, reasons = await run_in_threadpool(
            sec_yoy.scan_bytes, body.session, user.scope, mode, payload,body.strategyVersion
        )
        incomplete = True
    elif body.strategyVersion == MOMENTUM:
        from app.services.momentum_archive import selections_for
        selections,evidence,count,reasons,incomplete=await run_in_threadpool(selections_for,body.session)
    elif body.strategyVersion == VERSION:
        batch, snapshot = await run_in_threadpool(load, body.session)
        selections, evidence, incomplete = await run_in_threadpool(
            evaluate_batch, batch, snapshot, user.scope, mode
        )
        count = len(batch.events)
        reasons = [batch.evidenceClass, "RESEARCH_ONLY"] + (
            ["INCOMPLETE_INPUT_COVERAGE"] if incomplete else []
        )
    else:
        raise HTTPException(404, {"error": "UNKNOWN_STRATEGY_VERSION"})
    now = datetime.now(UTC)
    id = str(uuid4())
    result = dict(
        scanId=id,
        strategyVersion=body.strategyVersion,
        session=body.session.isoformat(),
        status="COMPLETE",
        coverage="PARTIAL" if incomplete else "COMPLETE",
        evaluated=count,
        matched=len(selections),
        reasonCodes=reasons,
    )
    if body.strategyVersion in {sec_yoy.VERSION, sec_yoy.BASIC_VERSION}:
        from app.services.issuer_coverage import observed
        result["issuerCoverage"] = await observed(db,user.scope,mode,body.session,now)
    db.add(
        DeskScan(
            id=id,
            scope=user.scope,
            mode=mode,
            session=body.session,
            created=now,
            result=result,
            selections=selections,
            evidence=evidence,
        )
    )
    return result


def scoped(scope):
    return select(DeskScan).where(
        DeskScan.scope == scope, DeskScan.mode == settings.TRADING_MODE.value
    )


async def find_evidence(db, user, sid):
    from sqlalchemy import cast
    from sqlalchemy.dialects.postgresql import JSONB

    row = await db.scalar(
        scoped(user.scope).where(cast(DeskScan.evidence, JSONB).has_key(sid)).limit(1)
    )
    if not row:
        raise HTTPException(404, {"error": "SIGNAL_NOT_FOUND"})
    return row.evidence[sid]
