import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.services.funded_issuer import Quote, issue


@pytest.fixture
async def book(db, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "INSTALLATION_ID", "race")
    scope = "test:race"
    for stmt in [
        "INSERT INTO trading_gates(environment,installation_id,gate_status) VALUES ('test','race','OPEN')",
        """INSERT INTO mandates(id,scope,revision,targets,drift_threshold_pct,confirmed_at,confirmed_by)
           VALUES ('mandate',:s,1,'{}',5,now(),'owner')""",
        "INSERT INTO strategies(id,name,version,status) VALUES('strategy','offline','v1','PAPER_ELIGIBLE')",
        """INSERT INTO scan_runs(id,strategy_id,scope,status,started_at,completed_at)
           VALUES ('scan','strategy',:s,'COMPLETED',now(),now())""",
    ]:
        await db.execute(text(stmt), {"s": scope})
    for acct in ["a", "b"]:
        for stmt in [
            """INSERT INTO accounts(id,scope,type,name,sync_status,broker_account_ref)
               VALUES (:a,:s,'TAXABLE','fixture','SYNCED',:a)""",
            """INSERT INTO book_snapshots(id,scope,account_id,source_id,file_digest,snapshot_type,
               as_of_utc,received_utc,effective_utc,matched) VALUES (:a,:s,:a,'offline','fixture','FULL',now(),now(),now(),true)""",
            """INSERT INTO risk_snapshots(id,scope,as_of_utc,equity_usd,household_equity_usd,risk_fraction,
            funded_account_id,funding_evidence_ref,settled_cash_usd,remaining_heat_usd,sector_caps,existing_sector_usd,pending_reserves)
            VALUES (:a,:s,now(),72000,100000,0.005,:a,'fixture-funding',50000,1000,'{"TECH":"0.25"}',
            '{"TECH":"22000"}','{"TECH":"1339.40"}')""",
            """INSERT INTO signals(id,scan_run_id,instrument_id,display_ticker,sue,entry_reference_price,stop_price,
               proposed_bound,session_window,eligibility_status) VALUES (:a,'scan',:a,'EX',1,82,75.80,83.03,'test','ELIGIBLE')""",
        ]:
            await db.execute(text(stmt), {"s": scope, "a": acct})
    await db.commit()
    now = datetime.now(UTC)

    def args(signal, account):
        return dict(
            signal_id=signal,
            account_id=account,
            risk_id=account,
            sector="TECH",
            fee=D("1.99"),
            observed_at=now - timedelta(seconds=5),
            expires_at=now + timedelta(seconds=40),
            policy_id="offline-reference",
            quote=Quote(
                signal,
                now,
                now - timedelta(minutes=2),
                now + timedelta(hours=1),
                D(82),
                D("81.99"),
                D(82),
                "offline-quote",
            ),
        )

    return SimpleNamespace(scope=scope, id="owner"), args


@pytest.mark.parametrize("cross_account", [True, False])
async def test_competing_issuers_share_sector_and_cash_mutex(book, engine, cross_account):
    user, args = book
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def request(sig, acct):
        try:
            async with sessions.begin() as db:
                ticket = await issue(db, user, **args(sig, acct))
                return ticket.proposed_shares
        except HTTPException as e:
            return e.detail["error"]

    results = await asyncio.gather(request("a", "a"), request("b", "b" if cross_account else "a"))
    assert sorted(map(str, results)) == ["20", "CAPACITY_EXHAUSTED"]
    async with sessions.begin() as db:
        assert (
            await db.execute(
                text("SELECT count(*),sum(reserved_usd),sum(fee_usd) FROM reservations")
            )
        ).one() == (1, D("1660.60"), D("1.99"))
        assert (
            await db.scalar(text("SELECT count(*) FROM tickets WHERE manifest_digest IS NOT NULL"))
        ) == 1
        assert await db.scalar(text("SELECT count(*) FROM order_wal_events")) == 0


async def test_issuance_rolls_back_and_rejects_missing_settled_cash(book, engine):
    user, args = book
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        await issue(db, user, **args("a", "a"))
        await db.rollback()
    async with sessions.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM reservations")) == 0
        await db.execute(text("UPDATE risk_snapshots SET settled_cash_usd=NULL WHERE id='a'"))
        with pytest.raises(HTTPException) as err:
            await issue(db, user, **args("a", "a"))
        assert err.value.detail["error"] == "VERIFIED_FUNDED_CAPACITY_REQUIRED"
