from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


MessageRole = Literal["USER", "ASSISTANT"]


class ThreadOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    subject: str | None = None
    created_at: datetime


class MessageOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    thread_id: str
    role: MessageRole
    content: str
    # Financial terms come from DB, not model output (U1).
    # This content field is model commentary only.
    created_at: datetime


class AskIn(BaseModel):
    content: str


class CreateThreadIn(BaseModel):
    subject: str | None = None
