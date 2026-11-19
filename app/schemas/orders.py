from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


WalEventType = Literal[
    "INTENT", "DISPATCH_STARTED", "FILL", "PARTIAL_FILL",
    "REJECT", "UNKNOWN", "BUST", "CORRECTION",
]
OrderStatus = Literal[
    "INTENT", "DISPATCHED", "FILLED", "PARTIAL_FILL",
    "REJECTED", "UNKNOWN", "CANCELLED",
]


class OrderOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    leg_id: str
    status: OrderStatus
    confirmed_quantity: Decimal
    broker_ref: str | None = None
    protection_status: str | None = None
    reconciliation_status: str | None = None
    updated_at: datetime


class FillEventOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: int
    leg_id: str
    event_type: WalEventType
    quantity: Decimal | None = None
    price: Decimal | None = None
    fee: Decimal | None = None
    broker_ref: str | None = None
    recorded_at: datetime
