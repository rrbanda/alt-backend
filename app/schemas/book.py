from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


SnapshotType = Literal["FULL", "DELTA"]


class ImportRequest(BaseModel):
    account_id: str
    source_id: str
    file_digest: str
    snapshot_type: SnapshotType
    as_of_utc: datetime
    control_total: Decimal | None = None


class BookSnapshotOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    account_id: str
    source_id: str
    file_digest: str
    snapshot_type: SnapshotType
    as_of_utc: datetime
    received_utc: datetime
    effective_utc: datetime
    control_total: Decimal | None = None
    matched: bool


class ImportResult(BaseModel):
    model_config = ConfigDict(frozen=True)
    snapshot_id: str
    status: Literal["STAGED", "CONFIRMED", "REJECTED", "DUPLICATE"]
    reason: str | None = None
