from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

TicketStatus = Literal[
    "OPEN",
    "MANUAL_CLAIMED",
    "GATEWAY_CLAIMED",
    "AUTHORIZED",
    "DECLINED",
    "EXPIRED",
    "PENDING_CLEARANCE",
    "RETIRED",
]
Channel = Literal["MANUAL", "GATEWAY"]
ReceiptStatus = Literal[
    "PENDING",
    "INTENT",
    "DISPATCHED",
    "ACKNOWLEDGED",
    "FILLED",
    "PARTIAL_FILL",
    "REJECTED",
    "CANCELLED",
    "UNKNOWN",
    "MANUAL_CONFIRMED",
    "AWAITING_EVIDENCE",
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
    revision: int
    mode: str | None
    manifest_digest: str | None
    canonical_manifest: str
    entry_tif: str | None
    stop_tif: str | None
    bound_price: Decimal
    stop_price: Decimal
    proposed_shares: Decimal
    authorized_at: datetime | None = None
    expires_at: datetime | None = None
    created_at: datetime
    legs: list[TicketLegOut]


class RevisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: Annotated[int, Field(ge=1, alias="expectedRevision")]


class AuthorizeIn(RevisionIn):
    # Sandbox profile only; never treat this signature as live authorization.
    grant_kind: Literal["TEST_SIGNATURE", "LIVE_SIGNATURE"] = Field(alias="grantKind")
    manifest_digest: str = Field(alias="manifestDigest", pattern=r"^[0-9a-f]{64}$")
    enrolled_key_id: str = Field(alias="enrolledKeyId", min_length=1, max_length=128)
    signature_hex: str = Field(alias="signatureHex", pattern=r"^[0-9a-fA-F]{128}$")


class DeclineIn(RevisionIn):
    reason: str


class ManualObsIn(RevisionIn):
    observation_type: str
    evidence_ref: str = Field(alias="evidenceRef", min_length=1, max_length=128)


class RequestClearanceIn(RevisionIn):
    reason: Literal["never_placed", "cancelled_at_provider"]


class ReceiptOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    ticket_id: str
    status: ReceiptStatus
    confirmed_quantity: Decimal | None = None
    broker_ref: str | None = None
    protection_status: str | None = None
    recorded_at: datetime
