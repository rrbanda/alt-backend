"""
Chat service — WP07.

U1: financial terms come from DB, not model output.
Model commentary cannot change stored quantities.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chat import ChatMessage, ChatThread


async def list_threads(session: AsyncSession, scope: str) -> list[ChatThread]:
    result = await session.execute(
        select(ChatThread).where(ChatThread.scope == scope).order_by(ChatThread.created_at.desc())
    )
    return list(result.scalars().all())


async def create_thread(session: AsyncSession, scope: str, subject: str | None) -> ChatThread:
    t = ChatThread(
        id=str(uuid.uuid4()),
        scope=scope,
        subject=subject,
        created_at=datetime.now(timezone.utc),
    )
    session.add(t)
    await session.flush()
    return t


async def get_thread(session: AsyncSession, thread_id: str, scope: str) -> ChatThread:
    result = await session.execute(
        select(ChatThread).where(ChatThread.id == thread_id, ChatThread.scope == scope)
    )
    t = result.scalar_one_or_none()
    if not t:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail={"error": "THREAD_NOT_FOUND"})
    return t


async def list_messages(session: AsyncSession, thread_id: str) -> list[ChatMessage]:
    result = await session.execute(
        select(ChatMessage).where(ChatMessage.thread_id == thread_id)
        .order_by(ChatMessage.created_at)
    )
    return list(result.scalars().all())


async def ask_question(
    session: AsyncSession, thread_id: str, content: str
) -> ChatMessage:
    """
    Records the user message. Model response is a separate ASSISTANT message.
    Financial terms are NEVER derived from model output (U1).
    """
    user_msg = ChatMessage(
        id=str(uuid.uuid4()),
        thread_id=thread_id,
        role="USER",
        content=content,
        created_at=datetime.now(timezone.utc),
    )
    session.add(user_msg)

    # Stub: echo as assistant (real implementation would call a read-only model)
    assistant_msg = ChatMessage(
        id=str(uuid.uuid4()),
        thread_id=thread_id,
        role="ASSISTANT",
        content="[Research note — financial terms come from your stored records, not this response.]",
        created_at=datetime.now(timezone.utc),
    )
    session.add(assistant_msg)
    await session.flush()
    return user_msg


async def list_activity(session: AsyncSession, scope: str) -> list:
    from app.models.activity import ActivityEvent
    result = await session.execute(
        select(ActivityEvent).where(ActivityEvent.scope == scope)
        .order_by(ActivityEvent.occurred_at.desc())
        .limit(50)
    )
    return list(result.scalars().all())
