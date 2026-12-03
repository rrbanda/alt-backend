from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict

StrategyStatus = Literal["RESEARCH_ONLY", "PAPER_ELIGIBLE", "LIVE_ELIGIBLE"]
SignalEligibility = Literal[
    "ELIGIBLE",
    "INELIGIBLE",
    "ENTRY_GAP_EXCEEDED",
    "DATA_UNAVAILABLE",
    "INSUFFICIENT_HISTORY",
    "PRE_ANNOUNCEMENT",
]
ScanStatus = Literal["RUNNING", "COMPLETED", "FAILED", "STALE"]
BacktestStatus = Literal["PENDING", "RUNNING", "COMPLETED", "FAILED"]


class StrategyOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    name: str
    version: str
    description: str
    status: StrategyStatus
    created_at: datetime


class ScanRunOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    strategy_id: str
    scope: str
    started_at: datetime
    completed_at: datetime | None = None
    status: ScanStatus
    candidate_count: int
    stale: bool


class SignalOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scan_run_id: str
    instrument_id: str
    display_ticker: str
    sue: Decimal
    entry_reference_price: Decimal
    stop_price: Decimal
    proposed_bound: Decimal
    session_window: str
    eligibility_status: SignalEligibility
    ineligibility_reason: str | None = None


class BacktestRequestIn(BaseModel):
    dataset_hash: str
    date_range_start: date
    date_range_end: date


class BacktestOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    strategy_id: str
    dataset_hash: str
    date_range_start: date
    date_range_end: date
    status: BacktestStatus
    gross_return: Decimal | None = None
    net_return: Decimal | None = None
    net_r: Decimal | None = None
    report_id: str | None = None
    created_at: datetime


class ResearchReportOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    strategy_id: str
    backtest_id: str | None = None
    status: StrategyStatus
    gross_return: Decimal | None = None
    net_return: Decimal | None = None
    net_r: Decimal | None = None
    limitations: list[str]
    created_at: datetime
