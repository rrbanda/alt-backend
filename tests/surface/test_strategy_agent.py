from datetime import UTC, datetime, timedelta

import httpx
import pytest
from jose import jwt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import strategy_agent_worker as worker
from app.config import settings
from app.database import get_db
from app.main import create_app
from app.models.strategy import StrategyActivation
from app.research.decisions import digest
from app.routers.strategy_agent import token
from app.services import strategy_agent as agent


@pytest.mark.parametrize(
    "fault", ["ok", "abstain", "timeout", "bad_ref", "paused", "late", "rules"]
)
async def test_scheduled_agent_round_trip(engine, monkeypatch, fault):
    for k, v in dict(
        ENVIRONMENT="test",
        INSTALLATION_ID="shadow-fixture",
        OWNER_SUBJECT="owner",
        DESK_ASSERTION_SECRET="D" * 40,
        STRATEGY_SERVICE_KEY="W" * 40,
        STRATEGY_RESULT_KEY="R" * 40,
        HERMES_MODEL="fixture-model",
    ).items():
        monkeypatch.setattr(settings, k, v)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    app = create_app()

    async def dbdep():
        async with sessions.begin() as db:
            yield db

    app.dependency_overrides[get_db] = dbdep
    now = datetime.now(UTC)
    slot = now.replace(second=0, microsecond=0)
    scope = settings.gate_scope
    async with sessions.begin() as db:
        await db.execute(
            text("""insert into accounts(id,scope,type,name,sync_status) values
            ('a',:s,'TAXABLE','test','SYNCED')"""),
            {"s": scope},
        )
        db.add(
            StrategyActivation(
                id="act",
                scope=scope,
                actor="owner",
                account_id="a",
                mode="PAPER",
                version=agent.day_breakout.VERSION if fault == "rules" else agent.VERSION,
                active=True,
                revision=1,
                next_check=now,
            )
        )
    baseline = dict(
        observationKind="ON_DEMAND",
        asOf=now.isoformat(),
        items=[
            dict(
                state="CONFIRMED",
                signalId="base",
                symbol="EX",
                expiresAt=(now + timedelta(seconds=50)).isoformat(),
            )
        ],
    )
    baseline["items"][0]["instrumentId"] = "aaaabbbb-0000-4000-8000-000000000001"
    if fault in {"ok", "rules"}:
        from zoneinfo import ZoneInfo
        from app.services.day_universe import DayUniverse

        asset = baseline["items"][0]["instrumentId"]
        snap = "f" * 64
        async with sessions.begin() as db:
            db.add(
                DayUniverse(
                    id=snap,
                    scope=scope,
                    version=agent.day_breakout.VERSION,
                    day=now.astimezone(ZoneInfo("America/New_York")).date(),
                    captured=now,
                    observed=now,
                    source_count=1,
                    members=[dict(symbol="EX", assetId=asset, volume=10)],
                )
            )
        baseline.update(
            strategyVersion=agent.day_breakout.VERSION,
            feed="iex",
            baselineDecisionAt=now.isoformat(),
            universeSnapshot=dict(id=snap, assetIds={"EX": asset}),
        )
        baseline["items"][0].update(
            expiresAt=(now + timedelta(seconds=9)).isoformat(),
            evidence=dict(
                ask="50.009",
                bid="49.98",
                rangeLow="47.12",
                rangeHigh="49.55",
                quoteAt=now.isoformat(),
            ),
        )
        monkeypatch.setattr(
            agent.day_breakout,
            "windows",
            lambda *_: [(now - timedelta(hours=1), now + timedelta(hours=1))],
        )
        baseline["items"] += [
            dict(
                symbol="FORM",
                state="WATCHING",
                reason="VOLUME_BELOW_THRESHOLD",
                instrumentId="aaaabbbb-0000-4000-8000-000000000002",
                signalId=None,
            ),
            dict(
                symbol="GAP",
                state="UNAVAILABLE",
                reason="OPENING_RANGE_BAR_NOT_RETURNED",
                signalId=None,
            ),
        ]
        if fault == "rules":
            from hashlib import sha256

            bar = (slot - timedelta(minutes=1)).isoformat()
            baseline["items"][0]["evidence"]["barStart"] = bar
            baseline["items"][0]["signalId"] = sha256(
                f"{agent.day_breakout.VERSION}:{snap}:EX:{bar}".encode()
            ).hexdigest()
    news = {
        "EX": [
            dict(
                ref="news:example",
                observedAt=now.isoformat(),
                excerpt="EX reports quarterly earnings.",
            )
        ]
    }
    async with sessions.begin() as db:
        rid = await agent.publish(db, "act", 1, slot, baseline, news, now)
    async with sessions.begin() as db:
        assert await agent.publish(db, "act", 1, slot, baseline, news, now) == rid
    sid = digest([rid, "base"])
    path = f"/api/v1/strategy-runs/{rid}/signals/{sid}/agent-evaluation"
    t = int(now.timestamp())
    owner = {
        "Authorization": "Bearer "
        + jwt.encode(
            dict(
                sub="owner",
                mode="PAPER",
                scope=scope,
                iat=t,
                exp=t + 120,
                iss=settings.DESK_ISSUER,
                aud=settings.DESK_AUDIENCE,
            ),
            settings.DESK_ASSERTION_SECRET,
            algorithm="HS256",
        )
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        if fault == "rules":
            q = (await c.get("/api/v1/trading/accounts/a/order-review", headers=owner)).json()
            w = (await c.get("/api/v1/trading/watchlist?accountId=a", headers=owner)).json()
            row = q["items"][0]
            terms = row["dayExecutionHandoff"]["terms"]
            assert q["strategyVersion"] == w["strategyVersion"] == agent.day_breakout.VERSION
            assert (
                terms["signalId"]
                == row["signalId"]
                == w["items"][0]["signalId"]
                == baseline["items"][0]["signalId"]
            )
            assert terms["entryExpiresAt"] == baseline["items"][0]["expiresAt"]
            assert (terms["limitUsd"], terms["stopUsd"]) == ("50.00", "47.12")
            assert row["disposition"] == "BLOCKED" and row["ticket"] is None
            async with sessions() as db:
                assert await db.scalar(text("select count(*) from strategy_agent_runs")) == 1
                assert await db.scalar(text("select count(*) from strategy_evaluations")) == 0
            return

        def h(aud, key):
            return {"Authorization": "Bearer " + token(aud, rid, sid, "a"), "Idempotency-Key": key}

        assert (await c.put(path, headers=owner | {"Idempotency-Key": "reject"})).status_code == 403
        queued = await c.put(path, headers=h("strategy-enqueue", "enqueue"))
        assert queued.status_code == 202, queued.text

        async def post(route, aud, packet, account, data):
            r = await c.post("/api/v1" + route, headers=h(aud, packet["evaluationId"]), json=data)
            r.raise_for_status()

        monkeypatch.setattr(worker, "post", post)

        async def model(p):
            if fault == "timeout":
                raise httpx.ReadTimeout("fixture")
            if fault == "paused":
                async with sessions.begin() as db:
                    (await db.get(StrategyActivation, "act")).active = False
            if fault == "late":
                async with sessions.begin() as db:
                    await db.execute(
                        text("update strategy_evaluations set expires=now() where id=:id"),
                        {"id": p["evaluationId"]},
                    )
            return agent.Finding(
                verdict="INSUFFICIENT_EVIDENCE" if fault == "abstain" else "SUPPORTED",
                explanation="Fixture evidence only.",
                evidenceRefs=["wrong" if fault == "bad_ref" else "news:example"],
            )

        monkeypatch.setattr(worker, "infer", model)
        await worker.deliver(sessions)
        await worker.deliver(sessions)
        await worker.deliver(sessions)
        r = (await c.get(path, headers=owner)).json()
        w = (await c.get("/api/v1/trading/watchlist?accountId=a", headers=owner)).json()
        q = (await c.get("/api/v1/trading/accounts/a/order-review", headers=owner)).json()
        assert [i["signalId"] for i in q["items"]] == [i["signalId"] for i in w["items"]]
        assert all(i["ticket"] is None for i in q["items"])
        assert r["status"] == (
            "ACCEPTED" if fault in ("ok", "abstain") else "EXPIRED" if fault == "late" else "FAILED"
        )
        if fault == "late":
            assert r["reasonCodes"] == ["HERMES_VERDICT_LATE"] and r["finding"] is None
        if fault in {"bad_ref", "timeout"}:
            expected = "HERMES_INVALID_CITATION" if fault == "bad_ref" else "HERMES_TIMEOUT"
            assert r["reasonCodes"] == [expected]
            assert expected in w["strategyResult"]["reasonCodes"]
        assert len(w["items"]) == (2 if fault == "ok" else 1)
        assert w["items"][0]["decisionStage"] == (
            "SUPPORTED" if fault == "ok" else "NOT_SUPPORTED" if fault == "abstain" else "BLOCKED"
        )
        assert w["strategyResult"]["counts"]["currentMatches"] == int(fault == "ok")
        if fault == "ok":
            handoff = r["dayExecutionHandoff"]
            assert handoff["terms"]["signalId"] == sid and handoff["terms"]["limitUsd"] == "50.00"
            assert (
                q["items"][0]["dayExecutionHandoff"] == handoff and q["items"][0]["ticket"] is None
            )
            assert w["items"][0]["instrumentId"] == baseline["items"][0]["instrumentId"]
            assert w["items"][1]["decisionStage"] == "FORMING"
            assert w["strategyResult"]["counts"]["unavailable"] == 1
            assert "OPENING_RANGE_BAR_NOT_RETURNED" in w["strategyResult"]["reasonCodes"]
            path_a = "/api/v1/trading/accounts/a/strategy"
            hist = (await c.get(path_a, headers=owner)).json()["runs"][0]
            assert (
                hist["counts"] == w["strategyResult"]["counts"]
                and hist["reasons"] == w["strategyResult"]["reasonCodes"]
            )
            assert (
                w["items"][0]["signalId"] == sid and w["items"][0]["eligibility"] == "RESEARCH_ONLY"
            )
            body = dict(
                evaluationId=r["evaluationId"], packetDigest=r["packetDigest"], finding=r["finding"]
            )
            assert (
                await c.post(path + "/result", json=body, headers=h("strategy-result", "retry"))
            ).json() == r
            changed = body | {"finding": body["finding"] | {"verdict": "CONTRADICTED"}}
            assert (
                await c.post(
                    path + "/result", json=changed, headers=h("strategy-result", "conflict")
                )
            ).status_code == 409
            pause = await c.put(
                path_a,
                headers=owner | {"Idempotency-Key": "pause"},
                json=dict(expectedRevision=1, strategyVersion=agent.VERSION, enabled=False),
            )
            assert pause.status_code == 200
            paused = (await c.get("/api/v1/trading/watchlist?accountId=a", headers=owner)).json()
            assert (
                paused["strategyResult"]["outcome"] == "PAUSED"
                and paused["strategyResult"]["itemsScanId"] == rid
            )
            assert all(not row["isCurrent"] for row in paused["items"])
    async with sessions() as db:
        for table, n in (("strategy_agent_runs", 1), ("strategy_evaluations", 1), ("tickets", 0)):
            assert await db.scalar(text("select count(*) from " + table)) == n
