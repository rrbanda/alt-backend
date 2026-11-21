"""AR-001/006: transaction-owned SEC ingestion. Never publish half a day of filings."""

from datetime import UTC, date, datetime
from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.models.sec_feed import SecBatch, SecFilingIndex, SecUniverse
from app.research.decisions import digest
from app.research.membership import Universe
from app.research.sec_yoy import ET, Export

LIMIT = 16 * 1024 * 1024


def check(raw):
    if not 0 < len(raw) <= LIMIT:
        raise ValueError("INVALID_FEED_SIZE")


async def batch_for(db, scope, mode, day):
    return await db.scalar(
        select(SecBatch).where(SecBatch.scope == scope, SecBatch.mode == mode, SecBatch.day == day)
    )


async def publish(db, scope, mode, day: date, source: str, raw: bytes):
    check(raw)
    if day >= datetime.now(ET).date():
        raise ValueError("SEC_FILING_DAY_NOT_COMPLETE")
    if not source.strip() or len(source) > 256:
        raise ValueError("SOURCE_REFERENCE_REQUIRED")
    export = Export.model_validate_json(raw)
    filings = export.filings
    if any(f.filed != day for f in filings) or len({f.cik for f in filings}) != len(filings):
        raise ValueError("INVALID_SEC_BATCH_DAY_OR_AMBIGUOUS_ISSUER")
    sha = sha256(raw).hexdigest()
    key = digest([scope, mode, day.isoformat(), source, sha])
    inserted = await db.scalar(
        insert(SecBatch)
        .values(
            id=key,
            scope=scope,
            mode=mode,
            day=day,
            source=source,
            sha256=sha,
            payload=raw,
            count=len(filings),
            received=datetime.now(UTC),
        )
        .on_conflict_do_nothing()
        .returning(SecBatch.id)
    )
    if not inserted:
        old = await batch_for(db, scope, mode, day)
        if old is None or old.id != key:
            raise ValueError("SEC_BATCH_REVISION_CONFLICT")
        return key
    if filings:
        await db.execute(
            insert(SecFilingIndex),
            [
                dict(
                    batch_id=key,
                    scope=scope,
                    mode=mode,
                    cik=f.cik,
                    accession=f.accession,
                    symbol=f.symbol,
                )
                for f in filings
            ],
        )
    return key


async def scan_payload(db, scope, mode, day):
    b = await batch_for(db, scope, mode, day)
    if b is None:
        raise HTTPException(503, {"error": "SEC_FILING_BATCH_MISSING"})
    if sha256(b.payload).hexdigest() != b.sha256:
        raise HTTPException(503, {"error": "SEC_BATCH_DIGEST_MISMATCH"})
    return b.payload


async def register_universe(db, scope, mode, effective, raw):
    check(raw)
    u = Universe.model_validate_json(raw)
    ends = {}
    for i in sorted(u.intervals, key=lambda x: (x.cik, x.start)):
        if i.cik in ends and ends[i.cik] >= i.start:
            raise ValueError("OVERLAPPING_SECURITY_INTERVALS")
        ends[i.cik] = i.through
    key = digest([scope, mode, effective.isoformat(), sha256(raw).hexdigest()])
    added = await db.scalar(
        insert(SecUniverse)
        .values(
            id=key,
            scope=scope,
            mode=mode,
            effective=effective,
            payload=raw,
            received=datetime.now(UTC),
        )
        .on_conflict_do_nothing()
        .returning(SecUniverse.id)
    )
    if not added and not await db.get(SecUniverse, key):
        raise ValueError("SEC_UNIVERSE_REVISION_CONFLICT")
    return key
