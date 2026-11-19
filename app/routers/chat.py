from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.schemas.chat import AskIn, CreateThreadIn, MessageOut, ThreadOut
from app.services import chat_service

router = APIRouter(tags=["chat"])


@router.get("/threads", response_model=list[ThreadOut])
async def list_threads(user: User = Depends(require_auth),
                        db: AsyncSession = Depends(get_db)) -> list[ThreadOut]:
    threads = await chat_service.list_threads(db, user.scope)
    return [ThreadOut(id=t.id, scope=t.scope, subject=t.subject, created_at=t.created_at)
            for t in threads]


@router.post("/threads", response_model=ThreadOut, status_code=201)
async def create_thread(body: CreateThreadIn, user: User = Depends(require_auth),
                         db: AsyncSession = Depends(get_db)) -> ThreadOut:
    t = await chat_service.create_thread(db, user.scope, body.subject)
    return ThreadOut(id=t.id, scope=t.scope, subject=t.subject, created_at=t.created_at)


@router.get("/threads/{thread_id}", response_model=ThreadOut)
async def get_thread(thread_id: str, user: User = Depends(require_auth),
                      db: AsyncSession = Depends(get_db)) -> ThreadOut:
    t = await chat_service.get_thread(db, thread_id, user.scope)
    return ThreadOut(id=t.id, scope=t.scope, subject=t.subject, created_at=t.created_at)


@router.get("/threads/{thread_id}/messages", response_model=list[MessageOut])
async def list_messages(thread_id: str, user: User = Depends(require_auth),
                         db: AsyncSession = Depends(get_db)) -> list[MessageOut]:
    msgs = await chat_service.list_messages(db, thread_id)
    return [MessageOut(id=m.id, thread_id=m.thread_id, role=m.role,  # type: ignore[arg-type]
                       content=m.content, created_at=m.created_at) for m in msgs]


@router.post("/threads/{thread_id}/messages", response_model=MessageOut, status_code=201)
async def ask_question(thread_id: str, body: AskIn, user: User = Depends(require_auth),
                        db: AsyncSession = Depends(get_db)) -> MessageOut:
    msg = await chat_service.ask_question(db, thread_id, body.content)
    return MessageOut(id=msg.id, thread_id=msg.thread_id, role=msg.role,  # type: ignore[arg-type]
                      content=msg.content, created_at=msg.created_at)
