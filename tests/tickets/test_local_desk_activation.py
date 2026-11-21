from datetime import UTC, datetime, timedelta

import httpx
from fastapi import FastAPI
from jose import jwt
from sqlalchemy import text

from app.config import TradingMode, settings
from app.database import get_db
from app.routers import standing_controls as controls
from tests.tickets.test_paper_auto_once import original  # noqa: F401


async def test_authenticated_desk_preview_enable_disable(original, engine, monkeypatch):  # noqa: F811
    factory, _, manifest, n, unused = original
    from alembic import command
    from alembic.config import Config

    def migrate(cx):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        command.upgrade(cfg, "head")

    async with engine.begin() as cx:
        await cx.run_sync(migrate)
    for k, v in dict(
        BOT_MODE="DISABLED",
        TRADING_MODE=TradingMode.PAPER,
        MOMENTUM_VALIDATION_WORKER=False,
        MOMENTUM_PAPER_AUTO=False,
        MOMENTUM_STANDING_PAPER=True,
        DESK_ASSERTION_SECRET="fixture-only-desk-secret",
    ).items():
        monkeypatch.setattr(settings, k, v)
    now = datetime.now(UTC)
    claims = dict(
        sub=settings.OWNER_SUBJECT,
        scope=settings.gate_scope,
        mode="PAPER",
        aud=settings.DESK_AUDIENCE,
        iss=settings.DESK_ISSUER,
        iat=int(now.timestamp()),
        exp=int((now + timedelta(minutes=1)).timestamp()),
    )

    def headers(changes={}):
        return {
            "Authorization": "Bearer "
            + jwt.encode(claims | changes, settings.DESK_ASSERTION_SECRET, algorithm="HS256"),
            "Idempotency-Key": "test-action",
        }

    async def identity(bound):
        assert bound == n
        return n

    async def sample(bound):
        assert bound == n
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

    monkeypatch.setattr(controls.paper, "identity", identity)
    monkeypatch.setattr(controls, "account_sample", sample)
    app = FastAPI()
    app.include_router(controls.router)

    async def scoped_db():
        async with factory.begin() as db:
            yield db

    app.dependency_overrides[get_db] = scoped_db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as c:
        opts = dict(swing=True, marketFallback=False)
        base = "/controls/standing-paper/"
        assert (await c.post(base + "preview", json=opts)).status_code == 401
        assert (
            await c.post(base + "preview", json=opts, headers=headers({"sub": "other"}))
        ).status_code == 403
        r = await c.post(base + "preview", json=opts, headers=headers())
        assert r.status_code == 200, r.text
        body = r.json()
        ref = body["digest"]
        packet = dict(policy=body["policy"], digest=ref)
        async with factory() as db:
            assert await db.scalar(text("select count(*) from standing_grants")) == 0
        assert (
            await c.post(base + "enable", json=packet | {"digest": "0" * 64}, headers=headers())
        ).status_code == 409
        for _ in range(2):
            assert (await c.post(base + "enable", json=packet, headers=headers())).json() == dict(
                standingGrant=ref
            )
        assert (
            await c.post(base + "disable", json={"digest": ref}, headers=headers())
        ).json() == dict(disabled=ref)
        async with factory() as db:
            assert (
                await db.scalar(
                    text("select count(*) from standing_grants where disabled_at is not null")
                )
                == 1
            )
            assert await db.scalar(text("select count(*) from paper_validation_tickets")) == 0
