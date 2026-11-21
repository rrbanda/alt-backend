"""AR-001/006: native localhost API, PostgreSQL, HTTP transport and a restarted delivery worker."""

import asyncio
import json
import os
import secrets
import socket
import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from jose import jwt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import BotMode, TradingMode, settings
from app.database import get_db
from app.main import create_app
from app.models.strategy import StrategyActivation
from app.services import strategy_agent


@asynccontextmanager
async def listen(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(app, lifespan="off", access_log=False, log_level="error")
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(8):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


@pytest.mark.parametrize("external", [False, True])
async def test_native_strategy_watchlist_after_worker_restart(engine, monkeypatch, external):
    config = dict(
        ENVIRONMENT="test",
        TRADING_MODE="PAPER",
        BOT_MODE="DISABLED",
        INSTALLATION_ID="native-smoke",
        OWNER_SUBJECT="fixture-owner",
        DESK_ASSERTION_SECRET=secrets.token_hex(32),
        STRATEGY_SERVICE_KEY=secrets.token_hex(32),
        STRATEGY_RESULT_KEY=secrets.token_hex(32),
        HERMES_MODEL="fixture",
        STRATEGY_NATIVE_CLAIM_KEY=secrets.token_hex(32),
    )
    for k, v in config.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(settings, "TRADING_MODE", TradingMode.PAPER)
    monkeypatch.setattr(settings, "BOT_MODE", BotMode.DISABLED)
    monkeypatch.setattr(settings, "STRATEGY_NATIVE_CONSUMER", external)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    api = create_app()

    async def session():
        async with sessions.begin() as db:
            yield db

    api.dependency_overrides[get_db] = session
    fixture = FastAPI()
    calls = []

    @fixture.post("/v1/chat/completions")
    async def response(request: Request):
        body = await request.json()
        assert request.headers["Authorization"] == "Bearer fixture-only"
        packet = json.loads(body["messages"][0]["content"])
        assert (
            packet["executionAuthority"] == "NONE"
            and packet["evidence"][0]["ref"] == "fixture:news"
        )
        calls.append(body["model"])
        finding = dict(
            verdict="SUPPORTED",
            explanation="Fixture issuer announced earnings.",
            evidenceRefs=["fixture:news"],
        )
        return {"choices": [{"message": {"content": json.dumps(finding)}}]}

    now = datetime.now(UTC)
    scope = settings.gate_scope
    async with sessions.begin() as db:
        await db.execute(
            text("""insert into accounts(id,scope,type,name,sync_status)
            values('a',:s,'TAXABLE','fixture','SYNCED')"""),
            {"s": scope},
        )
        db.add(
            StrategyActivation(
                id="act",
                scope=scope,
                account_id="a",
                actor=settings.OWNER_SUBJECT,
                mode="PAPER",
                revision=1,
                version=strategy_agent.VERSION,
                active=True,
                next_check=now,
            )
        )
        await db.flush()
        rid = await strategy_agent.publish(
            db,
            "act",
            1,
            now.replace(second=0, microsecond=0),
            dict(
                observationKind="ON_DEMAND",
                asOf=now.isoformat(),
                items=[
                    dict(
                        state="CONFIRMED",
                        symbol="EX",
                        signalId="fixture-signal",
                        expiresAt=(now + timedelta(seconds=50)).isoformat(),
                    )
                ],
            ),
            {
                "EX": [
                    dict(
                        ref="fixture:news",
                        observedAt=now.isoformat(),
                        excerpt="EX reported earnings.",
                    )
                ]
            },
            now,
        )
    async with listen(api) as base, listen(fixture) as hermes:
        env = {
            **os.environ,
            **config,
            "DATABASE_URL": engine.url.render_as_string(hide_password=False),
            "HERMES_API_URL": hermes + "/v1",
            "HERMES_API_KEY": "fixture-only",
            "STRATEGY_AGENT_ORIGIN": base,
            "STRATEGY_NATIVE_CONSUMER": str(external).lower(),
        }
        # Three separate processes: dispatch, inference + callback, replay after restart.
        for i in range(3):
            native = i > 0 and external
            args = (
                ["-m", "app.native_strategy_consumer", "--once"]
                if native
                else [
                    "-c",
                    "import asyncio;from app.strategy_agent_worker import deliver;asyncio.run(deliver())",
                ]
            )
            worker = await asyncio.create_subprocess_exec(
                sys.executable,
                *args,
                env=env
                if not native
                else {
                    k: v
                    for k, v in env.items()
                    if k
                    not in {
                        "DATABASE_URL",
                        "STRATEGY_SERVICE_KEY",
                        "STRATEGY_RESULT_KEY",
                        "DESK_ASSERTION_SECRET",
                    }
                },
            )
            async with asyncio.timeout(15):
                assert await worker.wait() == 0
        t = int(time.time())
        auth = {
            "Authorization": "Bearer "
            + jwt.encode(
                dict(
                    sub=settings.OWNER_SUBJECT,
                    mode="PAPER",
                    scope=scope,
                    iat=t,
                    exp=t + 60,
                    iss=settings.DESK_ISSUER,
                    aud=settings.DESK_AUDIENCE,
                ),
                settings.DESK_ASSERTION_SECRET,
                algorithm="HS256",
            )
        }
        async with httpx.AsyncClient(
            base_url=base + "/api/v1/", headers=auth, trust_env=False
        ) as client:
            run = (await client.get("strategy-runs/" + rid)).raise_for_status().json()
            date = (
                now.astimezone(__import__("zoneinfo").ZoneInfo("America/New_York"))
                .date()
                .isoformat()
            )
            report = (
                (
                    await client.get(
                        "strategies/STRAT-003-ORB/forward-comparison",
                        params=dict(accountId="a", start=date, end=date),
                    )
                )
                .raise_for_status()
                .json()
            )
            assert report["breakouts"] == report["advanced"] == 1
            assert report["candidates"][0]["signalId"] == run["evaluations"][0]["signalId"]
            assert report["arms"]["baseline"]["modeledNetUsd"] is None
            watch = (
                (await client.get("trading/watchlist", params={"accountId": "a"}))
                .raise_for_status()
                .json()
            )
        (evaluation,) = run["evaluations"]
        assert calls == ["fixture"] and evaluation["status"] == "ACCEPTED"
        assert (
            watch["items"][0]["signalId"] == evaluation["signalId"]
            and watch["strategyResult"]["matched"] == 1
        )
