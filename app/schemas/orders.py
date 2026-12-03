from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class OrderOut(BaseModel):
    orderId: str
    ticketId: str
    legId: str
    instrumentId: str
    role: Literal["ENTRY", "EXIT"]
    status: Literal[
        "PENDING",
        "ACKNOWLEDGED",
        "UNKNOWN",
        "PARTIAL",
        "FILLED",
        "REJECTED",
        "CANCELLED",
        "EXPIRED",
    ]
    requestedUnits: str
    filledUnits: str | None
    remainingUnits: str | None
    brokerOrderId: str | None
    observedAt: datetime


class OrderPage(BaseModel):
    accountId: str
    mode: Literal["PAPER", "LIVE"]
    observedAt: datetime
    coverage: Literal["PARTIAL"]
    nextCursor: str | None
    items: list[OrderOut]
