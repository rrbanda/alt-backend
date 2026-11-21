"""AR-004 / BT1: the executor login may stop once, never change authority."""

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.services import incident_journal as journal
from app.services import momentum_incident as incidents
from app.services.standing_worker_identity import verify

SCOPE = "paper:local-strategy-shadow"


async def test_executor_stop_commit_boundaries(engine, tmp_path, monkeypatch):
    # All fault injection and role setup are on the disposable fixture cluster.
    native = str(uuid4())
    for k, v in dict(
        MOMENTUM_VALIDATION_ACCOUNT_ID=native,
        PAPER_INCIDENT_DIR=str(tmp_path),
        INSTALLATION_ID="local-strategy-shadow",
        ENVIRONMENT="paper",
        DESK_ASSERTION_SECRET="",
        NEXTAUTH_SECRET="",
        PAPER_CLI_OWNER_VERIFIER="",
        PAPER_SERVICE_KEY_DIR="",
    ).items():
        monkeypatch.setattr(settings, k, v)
    journal.provision(tmp_path, native)
    password = uuid4().hex

    def migrate(cx, op, version):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        op(cfg, version)

    async with engine.begin() as cx:
        await cx.run_sync(migrate, command.downgrade, "0042")
        await cx.execute(
            text("""insert into trading_gates(id,environment,installation_id,gate_status,updated_at)
            values(1,'paper','local-strategy-shadow','FROZEN','2026-11-21 03:03:05.821536+00')""")
        )
        await cx.run_sync(migrate, command.upgrade, "head")
        await cx.execute(
            text(f"create role alt_paper_executor login noinherit password '{password}'")
        )
        for sql in Path("scripts/standing_executor_acl.sql").read_text().split(";"):
            if sql.strip():
                await cx.execute(text(sql))
        await cx.execute(
            text("""insert into accounts(id,scope,type,name,sync_status,broker_account_ref)
            values('desk',:s,'TAXABLE','fixture','SYNCED',:n)"""),
            dict(s=SCOPE, n=native),
        )
        await cx.execute(
            text("insert into standing_sleeves values(:s,'desk',:n,'{}')"), dict(s=SCOPE, n=native)
        )
        await cx.execute(
            text("""insert into standing_grants(id,scope,desk,native,generation,issued,expires,policy)
            values('fixture',:s,'desk',:n,0,now(),now()+interval '168 hours','{}')"""),
            dict(s=SCOPE, n=native),
        )
        await cx.execute(
            text("""insert into momentum_run_positions(id,scope,account_id,terms,state)
            values('pos',:s,'desk',cast(:p as json),'RECONCILE')"""),
            dict(
                s=SCOPE,
                p=json.dumps(
                    dict(
                        plan=dict(
                            id="pos",
                            desk="desk",
                            scope=SCOPE,
                            account=native,
                            standingGrant="fixture",
                            groupMode="ALT_MOM_STANDING_RANKED_BRACKET_V1",
                        )
                    )
                ),
            ),
        )
    login = create_async_engine(engine.url.set(username="alt_paper_executor", password=password))
    sessions = async_sessionmaker(login)
    try:
        async with sessions.begin() as db:
            await verify(db)
            assert await db.scalar(
                text("select session_user=current_user and current_user='alt_paper_executor'")
            )
            for sql in (
                "update trading_gates set gate_status='OPEN'",
                "delete from paper_executor_stops",
                "update standing_grants set disabled_at=null",
            ):
                with pytest.raises(DBAPIError, match="permission denied"):
                    async with db.begin_nested():
                        await db.execute(text(sql))
        key = journal.record(SCOPE, "desk", "pos", "MOM_BROKER_STATE_UNKNOWN")
        with pytest.raises(RuntimeError, match="LATCHED"):
            with journal.handoff():
                pytest.fail("broker handoff opened")
        async with engine.begin() as cx:
            await cx.execute(text("alter table paper_executor_stops add check(false)"))
        with pytest.raises(DBAPIError):
            await incidents.flush(sessions)
        async with engine.begin() as cx:
            assert (
                await cx.scalar(text("select count(*) from alerts where severity='CRITICAL'")) == 1
            )
            assert await cx.scalar(text("select generation from paper_validation_epochs")) == 0
            await cx.execute(
                text("alter table paper_executor_stops drop constraint paper_executor_stops_check")
            )
        # A full trigger application followed by an explicit rollback also must
        # leave the separately committed alert intact.
        async with login.connect() as cx:
            await cx.execute(
                text("insert into paper_executor_stops(alert_id,position_id) values(:k,'pos')"),
                dict(k=key),
            )
            await cx.rollback()
        async with engine.begin() as cx:
            assert await cx.scalar(text("select count(*) from alerts")) == 1
            assert await cx.scalar(text("select generation from paper_validation_epochs")) == 0
        await asyncio.gather(*(incidents.flush(sessions) for _ in range(4)))
        journal.record(SCOPE, "desk", "pos", "MOM_EXIT_PENDING")
        await incidents.flush(sessions)
        async with sessions.begin() as db:
            assert await db.scalar(text("select generation from paper_validation_epochs")) == 1
            assert (
                await db.execute(
                    text("""select generation_before,generation_after
                from paper_executor_stops order by generation_before""")
                )
            ).all() == [(0, 1), (1, 1)]
            assert await db.scalar(text("select count(*) from alerts")) == 2
        # Mount missing: never silently create an empty journal, and use
        # the independent DB witness even if the original transaction fails.
        ctx = SimpleNamespace(scope=SCOPE, leg_id="pos", terms={"deskAccount": "desk"})
        with monkeypatch.context() as mp:
            mp.setattr(settings, "PAPER_INCIDENT_DIR", str(tmp_path / "absent"))
            mp.setattr(journal, "_failed", False)
            with pytest.raises(sqlite3.Error):
                await incidents.latch(ctx, "MOM_AUTHORITY_REQUIRED", sessions)
            with pytest.raises(RuntimeError, match="UNHEALTHY"):
                with journal.handoff():
                    pytest.fail("storage fault allowed dispatch")
        async with sessions.begin() as db:
            assert await db.scalar(text("select count(*) from alerts")) == 3
            assert await db.scalar(text("select count(*) from paper_executor_stops")) == 3
            assert await db.scalar(text("select generation from paper_validation_epochs")) == 1
    finally:
        await login.dispose()
        async with engine.begin() as cx:
            await cx.execute(text("drop owned by alt_paper_executor"))
            await cx.execute(text("drop role alt_paper_executor"))
