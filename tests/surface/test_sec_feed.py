import asyncio
from datetime import date
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.sec_feed import SecBatch, SecFilingIndex
from app.research import sec_yoy
from app.services.sec_feed import publish, scan_payload


async def test_two_publishers_one_batch_restart_and_scope(engine):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    raw = Path("examples/data/sec-yoy/2025-05-02.json").read_bytes()
    day = date(2025, 5, 2)

    async def put():
        async with sessions.begin() as db:
            return await publish(db, "test:one", "PAPER", day, "fixture:source", raw)

    assert len(set(await asyncio.gather(put(), put()))) == 1
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(SecBatch)) == 1
        assert await db.scalar(select(func.count()).select_from(SecFilingIndex)) == 1
        recovered = await scan_payload(db, "test:one", "PAPER", day)
        assert (
            recovered == raw
            and len(sec_yoy.scan_bytes(day, "test:one", "PAPER", recovered)[0]) == 1
        )
        with pytest.raises(HTTPException, match="SEC_FILING_BATCH_MISSING"):
            await scan_payload(db, "test:other", "PAPER", day)
    async with sessions.begin() as db:
        with pytest.raises(ValueError, match="REVISION_CONFLICT"):
            await publish(db, "test:one", "PAPER", day, "fixture:source", b'{"filings":[]}')
    with pytest.raises(DBAPIError):
        async with sessions.begin() as db:
            await db.execute(text("DELETE FROM sec_batches"))


async def test_empty_batch_is_observed_but_missing_or_rolled_back_batch_is_not(engine):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    day = date(2025, 5, 2)
    async with sessions() as db:
        await publish(db, "test:one", "PAPER", day, "test:empty", b'{"filings":[]}')
        await db.rollback()
    async with sessions.begin() as db:
        with pytest.raises(HTTPException, match="SEC_FILING_BATCH_MISSING"):
            await scan_payload(db, "test:one", "PAPER", day)
        await publish(db, "test:one", "PAPER", day, "test:empty", b'{"filings":[]}')
    async with sessions() as db:
        payload = await scan_payload(db, "test:one", "PAPER", day)
        matches, _, n, _ = sec_yoy.scan_bytes(day, "test:one", "PAPER", payload)
        assert (n, matches) == (0, [])


async def test_scheduled_provider_uses_registered_universe_and_fences_competing_fetches(
    engine, monkeypatch
):
    import json
    from datetime import UTC, datetime, timedelta

    from app.config import settings
    from app.models.job_lease import JobLease
    from app.models.strategy import StrategyActivation
    from app.services import scheduled_intake as intake
    from app.services.sec_feed import register_universe

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    day = date(2025, 5, 2)
    now = datetime.now(UTC)
    for key, value in dict(
        SEC_USER_AGENT="offline-source",
        ENVIRONMENT="test",
        INSTALLATION_ID="intake",
        OWNER_SUBJECT="owner",
    ).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(intake, "slot", lambda *_: (day, now + timedelta(days=1)))
    u = json.dumps(
        dict(
            sourceRef="test:dated-map",
            intervals=[
                dict(
                    cik="0000320193",
                    symbol="AAPL",
                    start="2024-01-01",
                    knownAt="2024-01-01",
                    through="2025-12-31",
                )
            ],
        )
    ).encode()
    async with sessions.begin() as db:
        await db.execute(
            text("""INSERT INTO accounts(id,scope,type,name,sync_status) VALUES
            ('a','test:intake','TAXABLE','fixture','SYNCED')""")
        )
        db.add(
            StrategyActivation(
                id="basic",
                scope=settings.gate_scope,
                actor="owner",
                mode="PAPER",
                account_id="a",
                version=sec_yoy.BASIC_VERSION,
                revision=1,
                active=True,
                next_check=now,
            )
        )
        uid = await register_universe(db, settings.gate_scope, "PAPER", day, u)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def provider(issuers, start, end):
        calls.append((issuers, start, end))
        started.set()
        await release.wait()
        return []

    monkeypatch.setattr(intake, "fetch_universe_filings", provider)
    task = asyncio.create_task(intake.refresh_sec(sessions, now))
    try:
        await asyncio.wait_for(started.wait(), 3)
        await intake.refresh_sec(sessions, now)
    finally:
        release.set()
        await task
    await intake.refresh_sec(sessions, now)
    assert calls == [({"0000320193": "AAPL"}, day, day)]
    async with sessions() as db:
        batch = await db.scalar(select(SecBatch))
        assert batch.source == "SEC_COMPANYFACTS:" + uid and batch.count == 0
        assert (await db.scalar(select(JobLease))).completed_at is not None
