"""AR-007: decision context and delegation to Hermes, independent of UI transport."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.account import CommandResult
from app.research.decisions import digest
from app.services import hermes_client
from app.services.decision_context import ContextRef, resolve
from app.services.desk_commands import IntentKey, command_binding, run_command

router = APIRouter(prefix="/decision-contexts", tags=["Decision assistance"])
Owner = Annotated[User, Depends(require_auth)]
DB = Annotated[AsyncSession, Depends(get_db)]


class CommentaryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    context: ContextRef
    task: Literal["EXPLAIN_OUTCOME", "EXPLAIN_EVIDENCE_GAPS", "COMPARE_WITH_KEEP"]


@router.get("/{kind}/{resourceId}", operation_id="readDecisionContext")
async def context(
    kind: Literal["REPLAY", "WEALTH_PLAN", "SIGNAL", "TRADE_RECEIPT"],
    resourceId: str,
    revision: int,
    user: Owner,
    db: DB,
    accountId: str | None = None,
):
    return await resolve(
        db,
        user,
        ContextRef(kind=kind, resourceId=resourceId, revision=revision, accountId=accountId),
    )


@router.post("/commentary", operation_id="requestHermesCommentary")
async def commentary(body: CommentaryRequest, key: IntentKey, user: Owner, db: DB):
    terms = body.model_dump(mode="json")
    rid = body.context.resourceId
    existing = await db.get(
        CommandResult, command_binding(user, "requestHermesCommentary", rid, key)
    )
    if existing:
        if existing.digest != digest(terms):
            raise HTTPException(409, {"error": "IDEMPOTENCY_CONFLICT"})
        return existing.result
    facts = await resolve(db, user, body.context)
    if body.task == "COMPARE_WITH_KEEP" and body.context.kind != "WEALTH_PLAN":
        raise HTTPException(422, {"error": "WEALTH_PLAN_REQUIRED"})
    await db.rollback()
    packet = {
        k: facts[k] for k in ("kind", "outcome", "reasonCodes", "current", "executionAuthority")
    }
    narrative = (
        await hermes_client.explain(packet | {"task": body.task}) if facts["current"] else None
    )
    latest = await resolve(db, user, body.context)
    if latest != facts:
        narrative = None

    async def store():
        return dict(
            context=latest,
            commentary=narrative,
            source="HERMES" if narrative else None,
            status="STALE_CONTEXT"
            if not latest["current"]
            else "AVAILABLE"
            if narrative
            else "HERMES_UNAVAILABLE",
        )

    return await run_command(db, user, "requestHermesCommentary", rid, key, terms, store)
