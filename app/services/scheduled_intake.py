"""Acquire a scoped filing batch from EDGAR and publish it atomically in PostgreSQL."""

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.config import settings
from app.models.job_lease import JobLease
from app.models.sec_feed import SecUniverse
from app.models.strategy import StrategyActivation
from app.research import sec_yoy
from app.research.membership import Universe
from app.research.sec_universe import fetch_universe_filings
from app.services.activations import slot
from app.services.sec_feed import batch_for, publish


async def refresh_sec(sessions, now):
    mirror = settings.SEC_FILING_SOURCE == "NASDAQ_MIRROR"
    if not mirror and not settings.SEC_USER_AGENT:
        return
    scope = settings.gate_scope
    mode = settings.TRADING_MODE.value
    if mode != "PAPER" or settings.ENVIRONMENT not in {"test", "paper"}:
        raise ValueError("Paper deployment required")
    day, _ = slot(now, sec_yoy.VERSION)
    query = (
        select(SecUniverse)
        .where(SecUniverse.scope == scope, SecUniverse.mode == mode, SecUniverse.effective <= day)
        .order_by(SecUniverse.effective.desc())
        .limit(1)
    )
    holder = str(uuid4())
    async with sessions.begin() as db:
        due = await db.scalar(
            select(StrategyActivation.id)
            .where(
                StrategyActivation.scope == scope,
                StrategyActivation.mode == mode,
                StrategyActivation.actor == settings.OWNER_SUBJECT,
                StrategyActivation.active.is_(True),
                StrategyActivation.next_check <= now,
                StrategyActivation.version.in_([sec_yoy.VERSION, sec_yoy.BASIC_VERSION]),
            )
            .limit(1)
        )
        if not due or await batch_for(db, scope, mode, day):
            return
        repo = await db.scalar(query)
        if repo is None:
            raise ValueError("SEC_UNIVERSE_NOT_REGISTERED")
        uid, raw = repo.id, repo.payload
        clock = await db.scalar(select(func.now()))
        lease = await db.scalar(
            insert(JobLease)
            .values(
                scope=scope,
                job_kind="sec_intake",
                session_window=day.isoformat(),
                holder_id=holder,
                lease_generation=1,
                acquired_at=clock,
                expires_at=clock + timedelta(minutes=30),
            )
            .on_conflict_do_update(
                constraint="uq_job_lease_window",
                set_=dict(
                    holder_id=holder,
                    acquired_at=clock,
                    expires_at=clock + timedelta(minutes=30),
                    lease_generation=JobLease.lease_generation + 1,
                ),
                where=JobLease.expires_at <= clock,
            )
            .returning(JobLease.id)
        )
        if lease is None:
            return
    universe = Universe.model_validate_json(raw)
    issuers = {r.cik: r.symbol for r in universe.intervals if r.start <= day <= r.through}
    if not issuers:
        raise ValueError("NO_DATED_UNIVERSE_MEMBERS")
    if mirror:
        from app.research.nasdaq_filings import fetch

        export, proof = await fetch(issuers, day)
        filings = export.filings
        source = f"NASDAQ_QUOTEMEDIA:{uid}:{proof}"
    else:
        filings = await fetch_universe_filings(issuers, day, day)
        source = "SEC_COMPANYFACTS:" + uid
    if any(issuers.get(f.cik) != f.symbol for f in filings):
        raise ValueError("UNIVERSE_BINDING_CHANGED")
    data = sec_yoy.Export(filings=filings).model_dump_json().encode()
    async with sessions.begin() as db:
        fence = await db.get(JobLease, lease, with_for_update=True)
        clock = await db.scalar(select(func.now()))
        if fence.holder_id != holder or fence.expires_at <= clock:
            raise ValueError("SEC_INTAKE_LEASE_LOST")
        latest = await db.scalar(query)
        if not latest or latest.id != uid:
            raise ValueError("SEC_UNIVERSE_REVISION_CHANGED")
        fence.cursor = await publish(db, scope, mode, day, source, data)
        fence.completed_at = clock
