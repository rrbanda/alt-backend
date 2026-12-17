"""Scope-bound read tools. Remote model input is a separate, closed qualitative vocabulary."""

from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.config import settings
from app.models.replay import DecisionReplay
from app.services import wealth_decisions as wealth


class ContextRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["REPLAY", "WEALTH_PLAN"]
    resourceId: str = Field(min_length=1, max_length=256)
    revision: int = Field(ge=1, strict=True)
    accountId: str | None = None


async def resolve(db, user, ref: ContextRef):
    kind, rid = ref.kind, ref.resourceId
    stale = False
    if kind == "REPLAY":
        r = await db.scalar(
            select(DecisionReplay).where(
                DecisionReplay.id == rid,
                DecisionReplay.scope == user.scope,
                DecisionReplay.actor == user.id,
                DecisionReplay.mode == settings.TRADING_MODE.value,
            )
        )
        if not r:
            raise HTTPException(404, {"error": "REPLAY_NOT_FOUND"})
        result = r.verdict["result"]
        reasons = result.get("reasons", result.get("binding", []))
        outcome = result["outcome"]
        rev = 1
        citation = f"/api/v1/research/decision-replays/{rid}/explanation"
    else:
        record = await wealth.get(db, user, rid)
        plan = record["plan"]
        rev = plan["revision"]
        reasons = plan["reasonCodes"]
        outcome = record["outcome"]
        citation = f"/api/v1/household/plans/{rid}"
        stale = not await wealth.current(db, user, record)
    if rev != ref.revision:
        raise HTTPException(409, {"error": "DECISION_REVISION_CHANGED"})
    return dict(
        kind=kind,
        resourceId=rid,
        revision=rev,
        current=not stale,
        outcome=outcome,
        reasonCodes=reasons,
        citations=[citation],
        executionAuthority="NONE",
    )
