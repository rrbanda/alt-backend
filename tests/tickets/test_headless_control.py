import hashlib
import json
import secrets
from pathlib import Path
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.config import settings
from app.database import get_db
from app.research.decisions import digest
from app.routers import paper_backend, standing_controls
from app.services import standing_grant as g
from app.services.paper_credentials import local_owner
from tests.tickets.test_paper_auto_once import original  # noqa: F401


async def test_machine_reader_is_not_owner_and_terminal_grant_survives_restart(
    original, engine, monkeypatch, tmp_path
):  # noqa: F811
    factory, _, m, n, _ = original
    d = m["desk"]
    scope = settings.gate_scope
    now = datetime.now(UTC)

    def migrate(cx):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        command.upgrade(cfg, "head")

    async with engine.begin() as cx:
        await cx.run_sync(migrate)
    ident = uuid4().hex
    key = "arread_" + ident + "." + secrets.token_hex(32)
    path = tmp_path / (ident + ".json")
    path.write_text(
        json.dumps(
            dict(
                type="SERVICE_READ_V1",
                id=ident,
                scope=scope,
                native=n,
                permissions=["status"],
                issued=now.isoformat(),
                expires=(now + timedelta(days=1)).isoformat(),
                hash=hashlib.sha256(key.encode()).hexdigest(),
            )
        )
    )
    path.chmod(0o600)
    phrase = secrets.token_urlsafe(24)
    salt = secrets.token_bytes(16)
    verifier = hashlib.scrypt(
        phrase.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 2**20, dklen=32
    )
    op = tmp_path / "owner.json"
    op.write_text(
        json.dumps(
            dict(
                type="PAPER_CLI_OWNER_V1",
                scope=scope,
                native=n,
                owner=settings.OWNER_SUBJECT,
                salt=salt.hex(),
                verifier=verifier.hex(),
            )
        )
    )
    op.chmod(0o600)
    for k, v in dict(
        PAPER_SERVICE_KEY_DIR=str(tmp_path),
        PAPER_CLI_OWNER_VERIFIER=str(op),
        PAPER_CLI_UNTIL_DISABLED=True,
        BOT_MODE="DISABLED",
        MOMENTUM_VALIDATION_WORKER=False,
        MOMENTUM_STANDING_PAPER=True,
        MOMENTUM_PAPER_AUTO=False,
    ).items():
        monkeypatch.setattr(settings, k, v)
    api = FastAPI()
    api.include_router(paper_backend.router)
    api.include_router(standing_controls.router)

    async def dbs():
        async with factory.begin() as session:
            yield session

    api.dependency_overrides[get_db] = dbs
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://fixture"
    ) as c:
        h = {"X-API-Key": key}
        assert (await c.get("/paper-service/status", headers=h)).status_code == 200
        assert (await c.get("/paper-service/fills", headers=h)).status_code == 403
        assert (
            await c.post("/controls/standing-paper/enable", headers=h, json={})
        ).status_code == 401
        record = json.loads(path.read_text())

        async def sample(native):
            assert native == n
            return dict(
                at=now,
                reconciled=True,
                accountEquity="40000",
                bookedCash="40000",
                positions=[],
                orders=[],
                activities=[],
                openOrderIds=[],
            )

        monkeypatch.setattr(paper_backend, "account_sample", sample)
        from app.services.paper_credentials import READS

        for permitted in sorted(READS):
            path.write_text(json.dumps(record | {"permissions": [permitted]}))
            for view in sorted(READS):
                resp = await c.get("/paper-service/" + view, headers=h)
                assert resp.status_code == (200 if permitted == view else 403)
        assert (await c.get("/paper-service/status")).status_code == 403
        for override in (
            {"native": str(uuid4())},
            {"scope": "live:local-strategy-shadow"},
            {"expires": now.isoformat()},
            {"hash": "0" * 64},
        ):
            path.write_text(json.dumps(record | override))
            assert (await c.get("/paper-service/status", headers=h)).status_code == 403
        path.write_text(json.dumps(record))
        with monkeypatch.context() as mp:
            mp.setattr(settings, "ENVIRONMENT", "live")
            assert (await c.get("/paper-service/status", headers=h)).status_code == 403
        path.unlink()
        assert (await c.get("/paper-service/status", headers=h)).status_code == 403
    with pytest.raises(ValueError):
        local_owner(key, n)
    u = local_owner(phrase, n)
    # Drive the same command handler the owner runs. Only the terminal I/O and
    # broker observations are fixtures; verifier, grant service and DB are real.
    import getpass
    from types import SimpleNamespace
    from scripts import validation_control as cli
    from app.services import validation_book

    monkeypatch.setattr(cli, "async_session_factory", factory)
    monkeypatch.setattr(getpass, "getpass", lambda prompt: phrase)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    async def identity(native):
        assert native == n

    monkeypatch.setattr(cli.paper, "identity", identity)
    packet = await cli.run(
        SimpleNamespace(
            command="owner-preview", desk=d, swing=True, market_fallback=False, until_disabled=True
        )
    )
    b = packet["policy"]
    ref = digest(b)
    assert packet["digest"] == ref
    receipt = tmp_path / "preview.json"
    receipt.write_text(json.dumps(packet))
    enable = SimpleNamespace(command="owner-enable", packet=receipt)
    snap = dict(
        native=n,
        at=now,
        reconciled=True,
        availableCash="40000",
        bookedCash="40000",
        accountEquity="40000",
        externalAssets=[],
        openOrderIds=[],
    )
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await g.enable(db, u, b, ref, snap=snap, now=now)

    async def observed(native):
        return snap | {"at": datetime.now(UTC), "native": native}

    monkeypatch.setattr(validation_book, "account_sample", observed)
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    with pytest.raises(ValueError, match="EXPLICIT_PAPER_CONSENT"):
        await cli.run(enable)
    async with factory() as db:
        assert await db.scalar(text("select count(*) from standing_grants")) == 0
    monkeypatch.setattr("builtins.input", lambda prompt: "ENABLE PAPER " + ref)
    assert (await cli.run(enable))["standingGrant"] == ref
    async with factory.begin() as db:
        assert (await g.active(db, scope, d, n, now + timedelta(days=8)))["id"] == ref
    assert (await cli.run(SimpleNamespace(command="owner-disable", desk=d, grant=ref)))[
        "disabled"
    ] == ref
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await g.active(db, scope, d, n, now + timedelta(days=10))
        assert await db.scalar(text("select count(*) from paper_validation_tickets")) == 0
    assert (await cli.run(SimpleNamespace(command="owner-freeze")))["gate_status"] == "FROZEN"
    async with factory() as db:
        assert (
            await db.scalar(
                text("select generation from paper_validation_epochs where scope=:s"), dict(s=scope)
            )
            == 1
        )

    def downgrade(cx):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        command.downgrade(cfg, "0045")

    with pytest.raises(DBAPIError, match="Preserve backend owner authority history"):
        async with engine.begin() as cx:
            await cx.run_sync(downgrade)


async def test_executor_login_preflight(engine, monkeypatch):
    from app.services.standing_worker_identity import verify

    for key in (
        "DESK_ASSERTION_SECRET",
        "NEXTAUTH_SECRET",
        "PAPER_CLI_OWNER_VERIFIER",
        "PAPER_SERVICE_KEY_DIR",
    ):
        monkeypatch.setattr(settings, key, "")
    # Roll back cluster role creation even if an assertion fails.
    async with engine.connect() as cx:
        with pytest.raises(ValueError, match="ISOLATED_EXECUTOR"):
            await verify(cx)
        await cx.execute(text("create role alt_paper_executor login noinherit"))
        acl = Path("scripts/standing_executor_acl.sql").read_text()
        for sql in acl.split(";"):
            if sql.strip():
                await cx.execute(text(sql))
        await cx.execute(text("set local session authorization alt_paper_executor"))
        await verify(cx)
        for table in ("accounts", "trading_gates"):
            await cx.execute(text(f"select id from {table} for update"))
        assert await cx.scalar(text("select count(*) from standing_grants")) == 0
        with pytest.raises(DBAPIError, match="permission denied"):
            async with cx.begin_nested():
                await cx.execute(text("update standing_grants set disabled_at=now()"))
        await cx.execute(text("reset session authorization"))
        await cx.execute(text("grant insert(id) on standing_grants to alt_paper_executor"))
        await cx.execute(text("set local session authorization alt_paper_executor"))
        with pytest.raises(ValueError, match="ISOLATED_EXECUTOR"):
            await verify(cx)
