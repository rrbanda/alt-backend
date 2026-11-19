from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


class ClockOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    is_open: bool
    timestamp_utc: datetime
    next_open_utc: datetime | None = None
    next_close_utc: datetime | None = None


class CalendarSessionOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    date: date
    open_utc: datetime
    close_utc: datetime
    is_half_day: bool


class QuoteOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    instrument_id: str
    bid: Decimal | None = None
    ask: Decimal | None = None
    last: Decimal | None = None
    as_of_utc: datetime
    stale: bool  # True when no live provider (Q5)


class BarOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    instrument_id: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    timestamp_utc: datetime


class RegimeOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    regime: Literal["BULL", "BEAR", "NEUTRAL", "UNKNOWN"]
    # UNKNOWN when Q2 (regime version) is unresolved
    as_of_utc: datetime | None = None


class CorporateActionOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    instrument_id: str
    action_type: str
    effective_date: date
    description: str


class NewsSourceOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    instrument_id: str | None = None
    headline: str
    published_at: datetime
    source: str
