from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


TicketStatus = Literal[
    "OPEN", "MANUAL_CLAIMED", "GATEWAY_CLAIMED", "AUTHORIZED", "DECLINED",
    "EXPIRED", "PENDING_CLEARANCE", "RETIRED",
]
Channel = Literal["MANUAL", "GATEWAY"]
ReceiptStatus = Literal[
    "PENDING", "DISPATCHED", "FILLED", "PARTIAL_FILL", "REJECTED",
    "UNKNOWN", "MANUAL_CONFIRMED", "AWAITING_EVIDENCE",
]


class TicketLegOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    account_id: str
    side: Literal["BUY", "SELL"]
    quantity: Decimal


class TicketOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    instrument_id: str
    display_ticker: str
    channel: Channel | None = None
    status: TicketStatus
    bound_price: Decimal
    stop_price: Decimal
    proposed_shares: Decimal
    authorized_at: datetime | None = None
    expires_at: datetime | None = None
    created_at: datetime
    legs: list[TicketLegOut]


class ClaimManualIn(BaseModel):
    actor: str
    note: str | None = None


class AuthorizeIn(BaseModel):
    signer: str
    confirmed_terms: dict  # exact leg quantities and prices


class DeclineIn(BaseModel):
    actor: str
    reason: str


class ManualObsIn(BaseModel):
    actor: str
    observation_type: str
    details: dict


class RequestClearanceIn(BaseModel):
    actor: str
    note: str | None = None


class ReceiptOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    ticket_id: str
    status: ReceiptStatus
    confirmed_quantity: Decimal | None = None
    broker_ref: str | None = None
    protection_status: str | None = None
    recorded_at: datetime
