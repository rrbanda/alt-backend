from datetime import datetime
from uuid import uuid4
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker
from app.config import settings


@pytest.fixture
async def original(engine, monkeypatch):
    n = str(uuid4())
    desk = "testdesk"
    for k, v in dict(
        ENVIRONMENT="paper",
        INSTALLATION_ID="local-strategy-shadow",
        OWNER_SUBJECT="fixture-owner",
        MOMENTUM_VALIDATION_ACCOUNT_ID=n,
        MOMENTUM_PAPER_AUTO=False,
        TRADING_MODE="PAPER",
        MOMENTUM_VALIDATION_WORKER=True,
        BOT_MODE="PAPER",
        POSTFILL_PAPER_ENABLED=False,
    ).items():
        monkeypatch.setattr(settings, k, v)
    f = async_sessionmaker(engine, expire_on_commit=False)

    def migrate(cx, op, rev):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        op(cfg, rev)

    async with engine.begin() as cx:
        await cx.run_sync(migrate, command.downgrade, "0042")
        await cx.execute(
            text("""insert into trading_gates(id,environment,installation_id,gate_status,updated_at)
             values(1,'paper','local-strategy-shadow','FROZEN','2026-11-21 03:03:05.821536+00')""")
        )
        await cx.run_sync(migrate, command.upgrade, "0044")
        await cx.execute(
            text("""insert into accounts
             (id,scope,type,name,sync_status,method,provider,broker_account_ref)
             values(:d,:s,'TAXABLE','fixture','SYNCED','BROKER_READ','ALPACA',:n)"""),
            dict(d=desk, s=settings.gate_scope, n=n),
        )
    at = datetime.fromisoformat("2026-11-23T09:45:05-05:00")
    return f, None, {"desk": desk}, n, at
