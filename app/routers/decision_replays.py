from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.activity import ActivityEvent
from app.models.replay import DecisionReplay
from app.research.decisions import Household, evaluate
from app.schemas.replays import ReplayDecision, ReplayExplanation, ReplayStored, ReplayVerification
from app.services.desk_commands import IntentKey, run_command

router = APIRouter(prefix="/research/decision-replays", tags=["Research replay"])


@router.post(
    "", status_code=201, operation_id="evaluateResearchDecision", response_model=ReplayDecision
)
async def create(
    body: Household,
    key: IntentKey,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    packet = body.model_dump(mode="json")

    async def persist():
        verdict = evaluate(body)
        record = DecisionReplay(
            id=str(uuid4()),
            scope=user.scope,
            actor=user.id,
            mode=settings.TRADING_MODE.value,
            packet=packet,
            verdict=verdict,
        )
        db.add(record)
        db.add(
            ActivityEvent(
                id=str(uuid4()),
                scope=user.scope,
                event_type="RESEARCH_REPLAY",
                reference_id=record.id,
                description=f"Research replay: {verdict['result']['outcome']}.",
            )
        )
        return {"decisionId": record.id, **verdict}

    return await run_command(db, user, "evaluateResearchDecision", "", key, packet, persist)


@router.get("/{decision_id}", operation_id="readResearchDecision", response_model=ReplayStored)
async def retrieve(
    decision_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
):
    row = await db.scalar(
        select(DecisionReplay).where(
            DecisionReplay.id == decision_id,
            DecisionReplay.scope == user.scope,
            DecisionReplay.actor == user.id,
            DecisionReplay.mode == settings.TRADING_MODE.value,
        )
    )
    if not row:
        raise HTTPException(404, {"error": "REPLAY_NOT_FOUND"})
    return dict(decisionId=row.id, packet=row.packet, **row.verdict)


@router.get(
    "/{decision_id}/verification",
    operation_id="verifyResearchDecision",
    response_model=ReplayVerification,
)
async def verify(
    decision_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
):
    stored = await retrieve(decision_id, user, db)
    raw = stored.pop("packet")
    if raw.get("kind") != "HOUSEHOLD":
        raise HTTPException(410, {"error": "TRADING_REPLAY_RETIRED"})
    packet = Household.model_validate(raw)
    stored.pop("decisionId")
    return dict(decisionId=decision_id, matches=evaluate(packet) == stored)


@router.get(
    "/{decision_id}/explanation",
    operation_id="explainResearchDecision",
    response_model=ReplayExplanation,
)
async def explain(
    decision_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
):
    """Explicit allowlist: no client-provided strings, private book values or order authority."""
    stored = await retrieve(decision_id, user, db)
    result = stored["result"]
    return dict(
        evidenceKind=stored["evidenceKind"],
        policyVersion=stored["policyVersion"],
        outcome=result["outcome"],
        reasonCodes=result.get("reasons", []),
        binding=result.get("binding", []),
        conditions=result.get("evidence", {}).get("conditions", {}),
        executionAuthority="NONE",
    )
