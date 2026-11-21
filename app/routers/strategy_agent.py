"""AR-001: scheduler and Hermes adapter service boundaries."""

import time
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header
from jose import JWTError, jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.strategy import StrategyActivation
from app.models.strategy_agent import AgentRun, Evaluation
from app.research.decisions import digest
from app.services import strategy_agent as agent
from app.services.desk_commands import IntentKey, run_command

router = APIRouter(tags=["Strategy research"])
DB = Annotated[AsyncSession, Depends(get_db)]
HeaderAuth = Annotated[str | None, Header(alias="Authorization")]
PATH = "/strategy-runs/{runId}/signals/{signalId}/agent-evaluation"


@router.get(
    "/strategies/STRAT-003-ORB/forward-comparison", operation_id="compareForwardStrategySignals"
)
async def comparison(
    accountId: str,
    start: date,
    end: date,
    db: DB,
    user: Annotated[User, Depends(require_auth)],
    cursor: str | None = None,
):
    from app.services.strategy_comparison import report

    return await report(db, user, accountId, start, end, cursor)


def claim_token():
    n = int(time.time())
    return jwt.encode(
        dict(
            iss="strategy-native",
            aud="claim-dispatched",
            sub=settings.OWNER_SUBJECT,
            scope=settings.gate_scope,
            mode="PAPER",
            iat=n,
            exp=n + 15,
        ),
        settings.STRATEGY_NATIVE_CLAIM_KEY,
        algorithm="HS256",
    )


@router.post("/internal/hermes/strategy-work/claim", include_in_schema=False)
async def native_claim(db: DB, authorization: HeaderAuth = None):
    """Internal queue consumer. A committed claim can never be handed out twice."""
    k = settings.STRATEGY_NATIVE_CLAIM_KEY
    if (
        not settings.STRATEGY_NATIVE_CONSUMER
        or settings.TRADING_MODE != "PAPER"
        or settings.BOT_MODE != "DISABLED"
        or not settings.OWNER_SUBJECT
        or len(k) < 32
        or k
        in (
            settings.STRATEGY_SERVICE_KEY,
            settings.STRATEGY_RESULT_KEY,
            settings.DESK_ASSERTION_SECRET,
        )
    ):
        agent.deny(503, "NATIVE_CONSUMER_DISABLED")
    if not authorization or not authorization.startswith("Bearer "):
        agent.deny(401, "CLAIM_IDENTITY_REQUIRED")
    try:
        c = jwt.decode(
            authorization[7:],
            k,
            algorithms=["HS256"],
            issuer="strategy-native",
            audience="claim-dispatched",
            options={"require_iat": True, "require_exp": True},
        )
        if (c["sub"], c["scope"], c["mode"]) != (
            settings.OWNER_SUBJECT,
            settings.gate_scope,
            "PAPER",
        ) or not (c["iat"] <= time.time() < c["exp"] <= c["iat"] + 15):
            raise ValueError()
    except (JWTError, KeyError, ValueError, TypeError):
        agent.deny(403, "CLAIM_IDENTITY_INVALID")
    record = (
        await db.execute(
            select(Evaluation, AgentRun, StrategyActivation)
            .join(AgentRun, AgentRun.id == Evaluation.run)
            .join(StrategyActivation, StrategyActivation.id == AgentRun.activation)
            .where(
                AgentRun.scope == settings.gate_scope,
                StrategyActivation.actor == settings.OWNER_SUBJECT,
                StrategyActivation.active.is_(True),
                StrategyActivation.mode == "PAPER",
                StrategyActivation.version == agent.VERSION,
                StrategyActivation.revision == AgentRun.revision,
                Evaluation.status == "DISPATCHED",
                Evaluation.claimed.is_(False),
                Evaluation.expires > datetime.now(UTC),
            )
            .order_by(Evaluation.expires)
            .limit(1)
            .with_for_update(of=Evaluation, skip_locked=True)
        )
    ).one_or_none()
    if not record:
        return {"work": None}
    e, j, a = record
    if not await agent.current(db, j, a, e):
        e.status = "SUPERSEDED"
        e.reason = "NEWER_STRATEGY_RUN"
        return {"work": None}
    e.claimed = True
    e.claimed_at = datetime.now(UTC)
    result = {
        "work": e.packet,
        "resultAssertion": token("strategy-result", j.id, e.signal, a.account_id),
    }
    await db.commit()
    return result


def secret(aud):
    keys = [settings.STRATEGY_SERVICE_KEY, settings.STRATEGY_RESULT_KEY]
    if (
        settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT not in {"paper", "test"}
        or any(len(k) < 32 for k in keys)
        or len(set(keys)) != 2
        or any(
            k in {settings.DESK_ASSERTION_SECRET, settings.NEXTAUTH_SECRET, settings.AGENT_API_KEY}
            for k in keys
        )
    ):
        agent.deny(503, "STRATEGY_AGENT_SERVICES_NOT_ENROLLED")
    return keys[1 if aud == "strategy-result" else 0]


def token(aud, run, sid, account):
    now = int(time.time())
    return jwt.encode(
        dict(
            sub="hermes-adapter" if aud == "strategy-result" else "strategy-worker",
            aud=aud,
            iss="strategy-services",
            scope=settings.gate_scope,
            mode="PAPER",
            run=run,
            signal=sid,
            account=account,
            iat=now,
            exp=now + 60,
        ),
        secret(aud),
        algorithm="HS256",
    )


def principal(header, aud, run, sid):
    if not header or not header.startswith("Bearer "):
        agent.deny(401, "SERVICE_ASSERTION_REQUIRED")
    key = secret(aud)
    try:
        c = jwt.decode(
            header[7:],
            key,
            algorithms=["HS256"],
            audience=aud,
            issuer="strategy-services",
            options={"require_exp": True, "require_iat": True},
        )
        who = "hermes-adapter" if aud == "strategy-result" else "strategy-worker"
        if (c["sub"], c["scope"], c["mode"], c["run"], c["signal"]) != (
            who,
            settings.gate_scope,
            "PAPER",
            run,
            sid,
        ) or not (c["iat"] <= time.time() < c["exp"] <= c["iat"] + 60):
            raise ValueError()
        return User(who, None, c["scope"]), c["account"]
    except (JWTError, ValueError, KeyError, TypeError):
        agent.deny(403, "SERVICE_BINDING_INVALID")


@router.get(PATH, operation_id="getStrategyAgentEvaluation")
async def get(runId: str, signalId: str, db: DB, user: Annotated[User, Depends(require_auth)]):
    _, _, e = await agent.bound(db, user, runId, signalId)
    return agent.receipt(e)


@router.get("/strategy-runs/{runId}", operation_id="getScheduledStrategyRun")
async def baseline(runId: str, db: DB, user: Annotated[User, Depends(require_auth)]):
    j = await db.get(AgentRun, runId)
    if not j or j.scope != user.scope:
        agent.deny(404, "STRATEGY_RUN_NOT_FOUND")
    a = await db.get(StrategyActivation, j.activation)
    if not a or a.actor != user.id or a.scope != user.scope:
        agent.deny(404, "STRATEGY_RUN_NOT_FOUND")
    jobs = (
        await db.scalars(
            select(Evaluation).where(Evaluation.run == j.id).order_by(Evaluation.signal)
        )
    ).all()
    by_signal = {
        digest([j.id, i["signalId"]]): i["symbol"] for i in j.baseline["items"] if i.get("signalId")
    }
    return dict(
        runId=j.id,
        strategyVersion=agent.VERSION,
        baseline=j.baseline,
        evidencePackets=[e.packet for e in jobs if e.packet["evidence"]],
        evaluations=[agent.receipt(e) | dict(candidateSymbol=by_signal[e.signal]) for e in jobs],
        executionAuthority="NONE",
    )


@router.put(PATH, status_code=202, operation_id="queueStrategyAgentEvaluation")
async def queue(
    runId: str, signalId: str, key: IntentKey, db: DB, authorization: HeaderAuth = None
):
    u, account = principal(authorization, "strategy-enqueue", runId, signalId)
    j, a, e = await agent.bound(db, u, runId, signalId, True)
    if a.account_id != account:
        agent.deny(403, "ACCOUNT_BINDING_INVALID")

    async def work():
        if not await agent.current(db, j, a, e):
            agent.deny(409, "STRATEGY_RUN_SUPERSEDED")
        return agent.receipt(e)

    return await run_command(db, u, "queueStrategyAgentEvaluation", e.id, key, {}, work)


@router.post(PATH + "/result", operation_id="processStrategyAgentResult")
async def process(
    runId: str,
    signalId: str,
    body: agent.Result | agent.Failure,
    key: IntentKey,
    db: DB,
    authorization: HeaderAuth = None,
):
    u, account = principal(authorization, "strategy-result", runId, signalId)
    _, a, e = await agent.bound(db, u, runId, signalId, True)
    if a.account_id != account:
        agent.deny(403, "ACCOUNT_BINDING_INVALID")
    if (
        isinstance(body, agent.Result)
        and e.claimed
        and e.id == body.evaluationId
        and e.packet["packetDigest"] == body.packetDigest
        and (e.status == "DISPATCHED" or (e.status == "EXPIRED" and e.reason == "SIGNAL_EXPIRED"))
    ):
        if datetime.now(UTC) >= e.expires:
            e.status, e.reason = "EXPIRED", "HERMES_VERDICT_LATE"
            await db.commit()
            agent.deny(409, "EVALUATION_NOT_CURRENT")
        if not set(body.finding.evidenceRefs) <= {x["ref"] for x in e.packet["evidence"]}:
            e.status, e.reason = "FAILED", "HERMES_INVALID_CITATION"
            await db.commit()
            agent.deny(422, "EVIDENCE_REF_OUTSIDE_PACKET")
    return await run_command(
        db,
        u,
        "processStrategyAgentResult",
        e.id,
        key,
        body.model_dump(),
        lambda: agent.accept(db, u, runId, signalId, body),
    )


@router.post("/internal/hermes/strategy-evaluations", include_in_schema=False, status_code=202)
async def dispatch(packet: dict, key: IntentKey, db: DB, authorization: HeaderAuth = None):
    run, sid = packet.get("runId"), packet.get("signalId")
    u, account = principal(authorization, "hermes-dispatch", run, sid)
    j, a, e = await agent.bound(db, u, run, sid, True)
    if a.account_id != account:
        agent.deny(403, "ACCOUNT_BINDING_INVALID")
    if e.packet != packet or key != e.id:
        agent.deny(409, "PACKET_BINDING_CONFLICT")
    if not await agent.current(db, j, a, e):
        agent.deny(409, "STRATEGY_RUN_SUPERSEDED")
    if e.status == "QUEUED":
        e.status = "DISPATCHED"
    return {"evaluationId": e.id}
