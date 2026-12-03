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

# OpenAPI contract state enum
TicketState = Literal["REVIEWABLE", "CLAIMED", "VOID", "EXPIRED", "DECLINED"]
TicketEligibility = Literal["ALLOW", "REVIEW", "BLOCK"]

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


def _map_state(status: str) -> TicketState:
    return {
        "OPEN": "REVIEWABLE",
        "PENDING_CLEARANCE": "REVIEWABLE",
        "MANUAL_CLAIMED": "CLAIMED",
        "GATEWAY_CLAIMED": "CLAIMED",
        "AUTHORIZED": "CLAIMED",
        "DECLINED": "DECLINED",
        "EXPIRED": "EXPIRED",
        "RETIRED": "VOID",
    }.get(status, "REVIEWABLE")


def _map_eligibility(status: str) -> TicketEligibility:
    if status in {"DECLINED", "EXPIRED", "RETIRED"}:
        return "BLOCK"
    if status == "OPEN":
        return "ALLOW"
    return "REVIEW"


def _allowed_actions(status: str, channel: str | None) -> list[str]:
    if status == "OPEN":
        return ["claim-manual", "authorize", "decline"]
    if status == "MANUAL_CLAIMED":
        return ["manual-observations", "request-manual-clearance"]
    if status == "GATEWAY_CLAIMED":
        return ["authorize", "decline"]
    if status == "AUTHORIZED":
        return ["read-receipt"]
    if status == "PENDING_CLEARANCE":
        return ["read-receipt"]
    return []


class TicketLegOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    account_id: str
    side: Literal["BUY", "SELL"]
    quantity: Decimal


class TicketOut(BaseModel):
    """Internal representation — used by ticket_service.view()."""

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


class TicketResponse(BaseModel):
    """API-facing model matching the OpenAPI Ticket contract."""

    model_config = ConfigDict(frozen=True, populate_by_name=True)

    # Identity
    ticket_id: str = Field(alias="ticketId")
    account_id: str | None = Field(None, alias="accountId")
    signal_id: str | None = Field(None, alias="signalId")
    instrument_id: str = Field(alias="instrumentId")
    symbol: str
    strategy_version: str | None = Field(None, alias="strategyVersion")

    # State
    state: TicketState
    eligibility: TicketEligibility
    channel: Channel | None = None
    allowed_actions: list[str] = Field(default_factory=list, alias="allowedActions")
    reason_codes: list[str] = Field(default_factory=list, alias="reasonCodes")

    # Order terms
    entry_limit_usd: Decimal = Field(alias="entryLimitUsd")
    stop_usd: Decimal = Field(alias="stopUsd")
    proposed_shares: Decimal = Field(alias="proposedShares")

    # Risk metrics (computed from bound - stop)
    risk_per_share_usd: Decimal | None = Field(None, alias="riskPerShareUsd")
    planned_ticket_risk_usd: Decimal | None = Field(None, alias="plannedTicketRiskUsd")

    # Evidence refs
    evidence_refs: list[str] = Field(default_factory=list, alias="evidenceRefs")
    approval_required: bool = Field(True, alias="approvalRequired")

    # Timing
    authorized_at: datetime | None = Field(None, alias="authorizedAt")
    expires_at: datetime | None = Field(None, alias="expiresAt")
    created_at: datetime = Field(alias="createdAt")

    # Legs
    legs: list[TicketLegOut]

    @classmethod
    def from_ticket(
        cls,
        t: TicketOut,
        *,
        account_id: str | None = None,
    ) -> TicketResponse:
        risk_per_share = t.bound_price - t.stop_price
        return cls(
            ticketId=t.id,
            accountId=account_id or (t.legs[0].account_id if t.legs else None),
            signalId=None,  # populated by router from Ticket model
            instrumentId=t.instrument_id,
            symbol=t.display_ticker,
            strategyVersion=None,
            state=_map_state(t.status),
            eligibility=_map_eligibility(t.status),
            channel=t.channel,
            allowedActions=_allowed_actions(t.status, t.channel),
            reasonCodes=[],
            entryLimitUsd=t.bound_price,
            stopUsd=t.stop_price,
            proposedShares=t.proposed_shares,
            riskPerShareUsd=risk_per_share,
            plannedTicketRiskUsd=risk_per_share * t.proposed_shares,
            evidenceRefs=[],
            approvalRequired=True,
            authorizedAt=t.authorized_at,
            expiresAt=t.expires_at,
            createdAt=t.created_at,
            legs=t.legs,
        )


class PrepareTicketIn(BaseModel):
    """Request body for POST /trading/watchlist/{id}/tickets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str = Field(alias="accountId")
    signal_revision: int = Field(1, alias="signalRevision", ge=1)
    sector: str = Field(min_length=1, max_length=64)

    # Real-time quote — must be observed within the past 60 seconds
    opening_price_usd: Decimal = Field(alias="openingPriceUsd", gt=0)
    bid_usd: Decimal = Field(alias="bidUsd", gt=0)
    ask_usd: Decimal = Field(alias="askUsd", gt=0)
    quote_observed_at: datetime = Field(alias="quoteObservedAt")
    session_open_at: datetime = Field(alias="sessionOpenAt")
    session_close_at: datetime = Field(alias="sessionCloseAt")
    quote_source_ref: str = Field(alias="quoteSourceRef", min_length=1, max_length=256)

    # Fee estimate (round-trip commission + spread reserve)
    estimated_round_trip_fee_usd: Decimal = Field(
        alias="estimatedRoundTripFeeUsd", ge=0, default=Decimal("0")
    )


class RevisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: Annotated[int, Field(ge=1, alias="expectedRevision")]


class AuthorizeIn(RevisionIn):
    # Sandbox profile only; never treat this signature as live authorization.
    grant_kind: Literal["TEST_SIGNATURE", "LIVE_SIGNATURE", "PAPER_SIGNATURE"] = Field(
        alias="grantKind"
    )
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
    ticket_id: str = Field(alias="ticketId")
    status: ReceiptStatus
    confirmed_quantity: Decimal | None = Field(None, alias="confirmedQuantity")
    broker_ref: str | None = Field(None, alias="brokerRef")
    protection_status: str | None = Field(None, alias="protectionStatus")
    recorded_at: datetime = Field(alias="recordedAt")
