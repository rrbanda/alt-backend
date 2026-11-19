from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


AccountType = Literal["IRA_TRADITIONAL", "IRA_ROTH", "TAXABLE", "PLAN_401K", "OTHER"]
SyncStatus = Literal["PENDING", "SYNCED", "STALE", "ERROR", "DISCONNECTED"]
Classification = Literal["EQUITY", "BOND", "CASH", "REAL_ESTATE", "COMMODITY", "UNKNOWN"]


class AccountOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    accountId: str
    alias: str
    accountType: AccountType
    provider: str
    mode: Literal["PAPER", "LIVE"]
    capabilities: list[str]
    connectionState: Literal["MANUAL", "CONNECTED", "UNAVAILABLE", "REVOKED"]
    lastObservedAt: datetime | None


class EnrollAccountIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    alias: str = Field(min_length=1, max_length=256)
    accountType: AccountType
    provider: str = Field(min_length=1, max_length=256)
    method: Literal["MANUAL", "BROKER_READ"]


class AccountListOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    items: list[AccountOut]
    nextCursor: str | None


class HoldingOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    account_id: str
    instrument_id: str
    display_ticker: str | None = None
    quantity: Decimal
    cost_basis_per_share: Decimal
    classification: Classification | None = None
    as_of_utc: datetime


class EvidenceUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sourceType: Literal["STATEMENT", "MENU", "ELECTION", "PAYROLL", "ACTIVITY", "LOT"]
    sourceDate: date
    filename: str = Field(min_length=1, max_length=256)
    mediaType: str = Field(min_length=1, max_length=256)
    contentBase64: str = Field(min_length=1, max_length=13981016)


class TaxLotOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    holding_id: str
    lot_date: datetime
    quantity: Decimal
    cost_basis_per_share: Decimal


class EquityHistoryPoint(BaseModel):
    model_config = ConfigDict(frozen=True)
    as_of_utc: datetime
    equity_usd: Decimal
    source_id: str
