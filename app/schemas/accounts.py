from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


AccountType = Literal["IRA_TRADITIONAL", "IRA_ROTH", "TAXABLE", "PLAN_401K", "OTHER"]
SyncStatus = Literal["PENDING", "SYNCED", "STALE", "ERROR", "DISCONNECTED"]
Classification = Literal["EQUITY", "BOND", "CASH", "REAL_ESTATE", "COMMODITY", "UNKNOWN"]


class AccountOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    type: AccountType
    name: str
    broker_account_ref: str | None = None
    sync_status: SyncStatus
    connected_at: datetime | None = None
    disconnected_at: datetime | None = None


class EnrollAccountIn(BaseModel):
    type: AccountType
    name: str
    broker_account_ref: str | None = None


class AccountListOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    accounts: list[AccountOut]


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
