from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


ReservationStatus = Literal["ACTIVE", "RELEASED", "CANCELLED"]


class RiskSnapshotOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    equity_usd: Decimal
    household_equity_usd: Decimal
    sector_caps: dict[str, Decimal]
    existing_sector_usd: dict[str, Decimal]
    pending_reserves: dict[str, Decimal]
    risk_fraction: Decimal
    as_of_utc: datetime


class RiskEventOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    event_type: str
    description: str
    occurred_at: datetime


class ReservationOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    ticket_id: str
    account_id: str
    sector: str
    reserved_shares: Decimal
    reserved_usd: Decimal
    status: ReservationStatus
    created_at: datetime


class WhatIfRequest(BaseModel):
    instrument_id: str
    bound_price: Decimal
    stop_price: Decimal
    account_id: str


class WhatIfResult(BaseModel):
    model_config = ConfigDict(frozen=True)
    instrument_id: str
    proposed_shares: int
    planned_loss: Decimal
    notional: Decimal
    binding_constraint: str
    blocked: bool
    block_reason: str | None = None
