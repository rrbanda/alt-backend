"""Publish a frozen ALT-MOM-01 session archive; never create order authority."""

from datetime import UTC, date, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.models.strategy import DeskScan
from app.research.decisions import Frozen, Ref

MOMENTUM = "ALT-MOM-01.1.0.0"
ORB = "ALT-ORB-01.1.0.0"  # Opening Range Breakout — intraday, multi-stock, env-authorized
ET = ZoneInfo("America/New_York")


class ScanRequest(Frozen):
    strategyVersion: Ref
    session: date


async def scan(db, user, body):
    mode = settings.TRADING_MODE.value
    if body.strategyVersion != MOMENTUM:
        raise HTTPException(404, {"error": "UNKNOWN_STRATEGY_VERSION"})
    from app.services.momentum_archive import selections_for

    selections, evidence, count, reasons, incomplete = await run_in_threadpool(
        selections_for, body.session
    )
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
