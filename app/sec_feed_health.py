"""AR-001/E08: scoped, read-only SEC feed readiness signal for operator monitoring."""

import asyncio
import json
from datetime import UTC, datetime

from sqlalchemy import select

from app.config import settings
from app.database import async_session_factory
from app.models.job_lease import JobLease
from app.models.sec_feed import SecBatch, SecUniverse
from app.research.membership import Universe
from app.research.sec_yoy import VERSION
from app.services.activations import slot
from app.services.sec_feed import batch_for


async def status(db, now):
    scope = settings.gate_scope
    mode = settings.TRADING_MODE.value
    day, _ = slot(now, VERSION)
    batch = await batch_for(db, scope, mode, day)
    release = await db.scalar(
        select(SecUniverse)
        .where(SecUniverse.scope == scope, SecUniverse.mode == mode, SecUniverse.effective <= day)
        .order_by(SecUniverse.effective.desc())
        .limit(1)
    )
    count = (
        0
        if release is None
        else sum(
            r.start <= day <= r.through
            for r in Universe.model_validate_json(release.payload).intervals
        )
    )
    latest = await db.scalar(
        select(SecBatch.day)
        .where(SecBatch.scope == scope, SecBatch.mode == mode)
        .order_by(SecBatch.day.desc())
        .limit(1)
    )
    lease = await db.scalar(
        select(JobLease).where(
            JobLease.scope == scope,
            JobLease.job_kind == "sec_intake",
            JobLease.session_window == day.isoformat(),
        )
    )
    reasons = []
    if not batch:
        reasons.append("SEC_FILING_BATCH_MISSING")
        if not count:
            reasons.append("NO_EFFECTIVE_UNIVERSE_MEMBERS")
        if settings.SEC_FILING_SOURCE=="EDGAR" and not settings.SEC_USER_AGENT:
            reasons.append("SEC_CONTACT_NOT_CONFIGURED")
        if lease and not lease.completed_at and lease.expires_at and lease.expires_at <= now:
            reasons.append("SEC_INTAKE_LEASE_EXPIRED")
    return dict(
        observedAt=now.isoformat(),
        dueSession=day.isoformat(),
        status="BLOCKED" if reasons else "OBSERVED",
        batchRows=batch.count if batch else None,
        lastPublishedDay=latest.isoformat() if latest else None,
        effectiveIssuerCount=count,
        reasons=reasons,
    )


async def main():
    async with async_session_factory() as db:
        result = await status(db, datetime.now(UTC))
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
