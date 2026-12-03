from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

NextMoveCategory = Literal[
    "UNPROTECTED_POSITION",
    "UNRESOLVED_OUTCOME",
    "DATA_GAP",
    "ACTIONABLE_PLAN",
    "ACTIONABLE_TRADE",
    "NO_ACTION",
]
EffectiveMode = Literal["PAPER", "LIVE", "DISABLED"]


class NextMoveOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    category: NextMoveCategory
    description: str
    reference_id: str | None = None
    reference_type: str | None = None
    # on_target is suppressed when holdings read failed (U2)
    on_target: bool | None = None


class ActivityEventOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    event_type: str
    description: str
    reference_id: str | None = None
    occurred_at: datetime


class SessionOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    scope: str
    effective_mode: EffectiveMode
    # No broker detail, no account aliases or balances (BT5/ENTRY-1)


class CapabilityOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    task: str
    provider: str | None = None
    account_type: str | None = None
    jurisdiction: str | None = None
    status: Literal["VERIFIED", "PLANNED", "UNSUPPORTED", "NOT_VERIFIED"]
    # Public — contains no account aliases, orders, balances, or tokens (ENTRY-1)
