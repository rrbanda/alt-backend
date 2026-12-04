from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, tuple_

from app.config import settings
from app.models.chat import ChatMessage, ChatThread
from app.models.replay import DecisionReplay
from app.schemas.chat import MessageOut, ThreadOut


def threads(user):
    return select(ChatThread).where(
        ChatThread.scope == user.scope,
        ChatThread.actor == user.id,
        ChatThread.mode == settings.TRADING_MODE.value,
    )


async def thread(db, user, identifier):
    row = await db.scalar(threads(user).where(ChatThread.id == identifier))
    if row is None:
        raise HTTPException(404, {"error": "THREAD_NOT_FOUND"})
    return row


async def replay(db, user, identifier):
    row = await db.scalar(
        select(DecisionReplay).where(
            DecisionReplay.id == identifier,
            DecisionReplay.scope == user.scope,
            DecisionReplay.actor == user.id,
            DecisionReplay.mode == settings.TRADING_MODE.value,
        )
    )
    if row is None:
        raise HTTPException(404, {"error": "REPLAY_NOT_FOUND"})
    return row


def thread_view(t):
    return ThreadOut(
        threadId=t.id,
        title=t.subject or "",
        revision=1,
        decisionId=t.decision_id,
        createdAt=t.created_at,
    )


def message_view(m):
    return MessageOut(
        messageId=m.id,
        threadId=m.thread_id,
        role=m.role,
        text=m.content,
        observedAt=m.created_at,
        decisionRevision=m.decision_revision,
        citations=m.citations or [],
    )


async def page(db, query, model, mapper, cursor):
    if cursor is not None:
        tail = await db.scalar(query.where(model.id == cursor))
        if tail is None:
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        query = query.where(tuple_(model.created_at, model.id) > tuple_(tail.created_at, tail.id))
    rows = (await db.scalars(query.order_by(model.created_at, model.id).limit(101))).all()
    return dict(
        items=[mapper(r) for r in rows[:100]], nextCursor=rows[99].id if len(rows) > 100 else None
    )


async def create(db, user, body):
    if body.decisionId is not None:
        await replay(db, user, body.decisionId)
    t = ChatThread(
        id=str(uuid4()),
        scope=user.scope,
        actor=user.id,
        mode=settings.TRADING_MODE.value,
        subject=body.title,
        decision_id=body.decisionId,
    )
    db.add(t)
    await db.flush()
    return thread_view(t).model_dump(mode="json")


REASONS = {
    "QUOTE_STALE_OR_UNAVAILABLE": "The entry quote was missing or too old for this decision.",
    "ENTRY_OR_BOOK_EXPIRED": "The entry window or the account observation had expired.",
    "EPS_VINTAGE_REQUIRED": "Comparable earnings evidence available before release was missing.",
    "UNCLASSIFIED_HOLDING": "At least one holding must be classified before allocation can be calculated.",  # noqa: E501
    "INSUFFICIENT_IRA_CASH": "The available IRA cash could not fund the proposed exchanges.",
}


async def answer(db, user, t, body):
    if body.expectedRevision != 1:
        raise HTTPException(409, {"error": "REVISION_CONFLICT"})
    if not t.decision_id:
        raise HTTPException(503, {"error": "DECISION_CONTEXT_REQUIRED"})
    r = await replay(db, user, t.decision_id)
    question = " ".join(body.text.lower().strip(" ?.!").split())
    if question not in {
        "why was this decision blocked",
        "explain this decision",
        "why",
        "why was this blocked",
        "what does this mean for me",
    }:
        raise HTTPException(503, {"error": "GROUNDED_EXPLAINER_UNAVAILABLE"})
    result = r.verdict["result"]
    reasons = result.get("reasons") or result.get("binding") or []
    parts = [f"Stored replay outcome: {result['outcome']} (revision 1)."]
    for code in reasons:
        parts.append(f"{REASONS.get(code, code.replace('_', ' ').capitalize() + '.')} [{code}]")
    parts.append("This research scenario has no execution authority.")
    citation = f"/api/v1/research/decision-replays/{r.id}/explanation"
    for role, text, citations in [
        ("USER", body.text, []),
        ("ASSISTANT", " ".join(parts), [citation]),
    ]:
        msg = ChatMessage(
            id=str(uuid4()),
            thread_id=t.id,
            role=role,
            content=text,
            decision_revision=1,
            citations=citations,
        )
        db.add(msg)
        await db.flush()
    return message_view(msg).model_dump(mode="json")
