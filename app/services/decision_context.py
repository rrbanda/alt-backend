"""Scope-bound read tools. Remote model input is a separate, closed qualitative vocabulary."""

from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.config import settings
from app.models.replay import DecisionReplay
from app.services import session_scan, trade_receipts
from app.services import wealth_decisions as wealth
from app.services.account_service import require_account


class ContextRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["REPLAY", "WEALTH_PLAN", "SIGNAL", "TRADE_RECEIPT"]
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
    elif kind == "WEALTH_PLAN":
        record = await wealth.get(db, user, rid)
        plan = record["plan"]
        rev = plan["revision"]
        reasons = plan["reasonCodes"]
        outcome = record["outcome"]
        citation = f"/api/v1/household/plans/{rid}"
        stale = not await wealth.current(db, user, record)
    elif kind == "SIGNAL":
        if not ref.accountId:
            raise HTTPException(400, {"error": "ACCOUNT_REQUIRED"})
        await require_account(db, ref.accountId, user.scope)
        ev = await session_scan.find_evidence(db, user, rid)
        rev = 1
        outcome = "RESEARCH_ONLY"
        reasons = ev["vetoes"]
        from urllib.parse import quote

        citation = (
            f"/api/v1/trading/watchlist/{rid}/evidence?accountId={quote(ref.accountId, safe='')}"
        )
    else:
        receipt = await trade_receipts.receipt(db, user, rid)
        rev = receipt["revision"]
        outcome = receipt["state"]
        reasons = receipt["reasonCodes"]
        citation = f"/api/v1/tickets/{rid}/receipt"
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
