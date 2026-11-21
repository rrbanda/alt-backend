"""AR-001: SEC issuer coverage is separate from the count of input filings."""

import re

from sqlalchemy import select

from app.config import settings
from app.models.job_lease import JobLease
from app.models.sec_feed import SecUniverse
from app.research.membership import Universe
from app.services.sec_feed import batch_for


def members(universe, day):
    return sorted(
        (
            dict(cik=r.cik, symbol=r.symbol)
            for r in Universe.model_validate_json(universe.payload).intervals
            if r.start <= day <= r.through
        ),
        key=lambda r: (r["symbol"], r["cik"]),
    )


async def attempted(db, scope, mode, day, now):
    row = await db.scalar(
        select(SecUniverse)
        .where(
            SecUniverse.scope == scope,
            SecUniverse.mode == mode,
            SecUniverse.effective <= day,
            SecUniverse.received <= now,
        )
        .order_by(SecUniverse.effective.desc())
        .limit(1)
    )
    return dict(
        filingDate=day.isoformat(),
        provider=settings.SEC_FILING_SOURCE,
        batchId=None,
        universeRevision=row.id if row else None,
        expected=members(row, day) if row else None,
        checked=None,
    )


async def observed(db, scope, mode, day, as_of):
    batch = await batch_for(db, scope, mode, day)
    if not batch or batch.received > as_of:
        return None
    info = dict(
        filingDate=day.isoformat(),
        provider="IMPORTED_BATCH",
        batchId=batch.id,
        universeRevision=None,
        expected=None,
        checked=None,
    )
    m = re.fullmatch(r"(NASDAQ_QUOTEMEDIA):([a-f0-9]{64}):[a-f0-9]{64}", batch.source)
    edgar = re.fullmatch(r"(SEC_COMPANYFACTS):([a-f0-9]{64})", batch.source)
    if not (match := m or edgar):
        return info
    lease = await db.scalar(
        select(JobLease).where(
            JobLease.scope == scope,
            JobLease.job_kind == "sec_intake",
            JobLease.session_window == day.isoformat(),
            JobLease.completed_at.is_not(None),
            JobLease.completed_at <= as_of,
        )
    )
    universe = await db.get(SecUniverse, match[2])
    if (
        not lease
        or lease.cursor not in (None, batch.id)
        or not universe
        or (
            universe.scope != scope
            or universe.mode != mode
            or universe.effective > day
            or universe.received > batch.received
            or lease.acquired_at > batch.received
        )
    ):
        return info
    expected = members(universe, day)
    # The mirror publishes only after every listed issuer page succeeded. EDGAR's
    # companyfacts extractor can silently omit a missing feed; don't assert coverage.
    return info | dict(
        provider="NASDAQ_MIRROR" if m else "EDGAR",
        universeRevision=universe.id,
        expected=expected,
        checked=expected if m else None,
    )
