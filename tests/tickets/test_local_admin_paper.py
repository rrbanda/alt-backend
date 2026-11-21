from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services import standing_grant as g
from scripts import paper_admin as admin
from tests.tickets.test_paper_auto_once import original  # noqa: F401


async def test_explicit_admin_only_persisted_until_stop(original, engine, monkeypatch):  # noqa: F811
    _, _, manifest, n, _ = original
    desk = manifest["desk"]
    for k, v in dict(
        BOT_MODE="DISABLED",
        MOMENTUM_PAPER_AUTO=False,
        MOMENTUM_VALIDATION_WORKER=False,
        MOMENTUM_STANDING_PAPER=True,
        PAPER_CLI_OWNER_VERIFIER="",
        PAPER_CLI_UNTIL_DISABLED=False,
    ).items():
        monkeypatch.setattr(settings, k, v)

    def migrate(cx):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        command.upgrade(cfg, "head")

    async def sample(native):
        assert native == n
        return dict(
            native=n,
            at=datetime.now(UTC),
            reconciled=True,
            availableCash="40000",
            bookedCash="40000",
            accountEquity="40000",
            externalAssets=[],
            openOrderIds=[],
        )

    monkeypatch.setattr(admin, "account_sample", sample)
    # Outer connection never commits cluster roles. Independent ORM sessions
    # model the control handoff followed by a fresh executor context.
    async with engine.connect() as cx:
        await cx.run_sync(migrate)
        for name in ("control", "reader", "executor"):
            await cx.execute(text("create role alt_paper_" + name + " login noinherit"))
        for filename in ("standing_control_acl.sql", "standing_executor_acl.sql"):
            for sql in Path("scripts", filename).read_text().split(";"):
                if sql.strip():
                    await cx.execute(text(sql))

        async def login(name):
            await cx.execute(text("reset session authorization"))
            await cx.execute(text("set local session authorization alt_paper_" + name))

        for name in ("reader", "executor"):
            await login(name)
            async with AsyncSession(bind=cx) as db:
                with pytest.raises(ValueError, match="CONTROL_LOGIN"):
                    await admin.perform(db, "activate-paper", desk, 501)
        await login("control")
        async with AsyncSession(bind=cx) as db:
            assert await db.scalar(text("select count(*) from standing_grants")) == 0
            with pytest.raises(ValueError, match="EXPLICIT_ADMIN_ACTION"):
                await admin.perform(db, "activate-paper", desk, 501)
            got = await admin.perform(db, "activate-paper", desk, 501, "swing")
            await db.commit()
        await login("executor")
        later = datetime.now(UTC) + timedelta(days=90)
        async with AsyncSession(bind=cx) as db:
            row = await g.active(db, settings.gate_scope, desk, n, later)
            assert row["id"] == got["standingGrant"] and row["expires"] is None
            assert row["policy"]["strategyEnabled"] and not row["policy"]["allowMarketFallback"]
            assert await db.scalar(text("select count(*) from paper_validation_tickets")) == 0
        await login("control")
        async with AsyncSession(bind=cx) as db:
            with pytest.raises(ValueError, match="ACTIVE_GRANT"):
                await admin.perform(db, "activate-paper", desk, 501, "swing")
            assert (await admin.perform(db, "pause-entries", desk, 501))["pausedGrant"] == got[
                "standingGrant"
            ]
            with pytest.raises(ValueError, match="DISABLED"):
                await g.active(db, settings.gate_scope, desk, n, later)
            assert (
                await g.active(
                    db,
                    settings.gate_scope,
                    desk,
                    n,
                    later,
                    for_entry=False,
                    grant_id=got["standingGrant"],
                )
            )["id"] == got["standingGrant"]
            await admin.perform(db, "stop-paper", desk, 501)
            await db.commit()
        await login("executor")
        async with AsyncSession(bind=cx) as db:
            with pytest.raises(ValueError, match="GATE_OR_ACCOUNT"):
                await g.active(db, settings.gate_scope, desk, n, later)
