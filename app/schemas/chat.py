from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateThreadIn(Model):
    title: str = Field(max_length=512)
    decisionId: str | None


class AskIn(Model):
    expectedRevision: int = Field(strict=True, ge=1)
    text: str = Field(min_length=1, max_length=4000)


class ThreadOut(Model):
    threadId: str
    revision: int
    title: str
    decisionId: str | None
    createdAt: datetime


class MessageOut(Model):
    messageId: str
    threadId: str
    role: Literal["USER", "ASSISTANT"]
    text: str
    observedAt: datetime
    decisionRevision: int | None
    citations: list[str]


class ThreadPage(Model):
    items: list[ThreadOut]
    nextCursor: str | None


class MessagePage(Model):
    items: list[MessageOut]
    nextCursor: str | None
