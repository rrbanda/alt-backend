from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.chat import ChatMessage, ChatThread
from app.schemas.chat import AskIn, CreateThreadIn, MessageOut, MessagePage, ThreadOut, ThreadPage
from app.services import chat_service as service
from app.services.desk_commands import IntentKey, run_command

router = APIRouter(tags=["Grounded chat"])
Owner = Annotated[User, Depends(require_auth)]
DB = Annotated[AsyncSession, Depends(get_db)]


@router.get("/threads", operation_id="listChatThreads", response_model=ThreadPage)
async def list_threads(user: Owner, db: DB, cursor: str | None = None):
    return await service.page(db, service.threads(user), ChatThread, service.thread_view, cursor)


@router.post("/threads", operation_id="createChatThread", response_model=ThreadOut, status_code=201)
async def create(body: CreateThreadIn, key: IntentKey, user: Owner, db: DB):
    return await run_command(
        db,
        user,
        "createChatThread",
        "",
        key,
        body.model_dump(),
        lambda: service.create(db, user, body),
    )


@router.get("/threads/{id}", operation_id="getChatThread", response_model=ThreadOut)
async def get_thread(id: str, user: Owner, db: DB):
    return service.thread_view(await service.thread(db, user, id))


@router.get("/threads/{id}/messages", operation_id="listMessages", response_model=MessagePage)
async def messages(id: str, user: Owner, db: DB, cursor: str | None = None):
    await service.thread(db, user, id)
    return await service.page(
        db,
        select(ChatMessage).where(ChatMessage.thread_id == id),
        ChatMessage,
        service.message_view,
        cursor,
    )


@router.post(
    "/threads/{id}/messages", operation_id="askDecisionQuestion", response_model=MessageOut
)
async def ask(id: str, body: AskIn, key: IntentKey, user: Owner, db: DB):
    t = await service.thread(db, user, id)
    return await run_command(
        db,
        user,
        "askDecisionQuestion",
        id,
        key,
        body.model_dump(),
        lambda: service.answer(db, user, t, body),
    )
