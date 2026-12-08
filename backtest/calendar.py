"""Trading calendar utilities for the backtest.

Uses ``pandas_market_calendars`` with the NYSE calendar (XNYS) which covers
NYSE, NASDAQ, AMEX, ARCA, and BATS — all exchanges in the backtest universe.

Half days (e.g. day after Thanksgiving) close at 13:00 ET.
The engine MUST call ``session_times(d)`` and never hardcode 16:00.

All returned datetimes are UTC-aware.
"""

from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd
import pandas_market_calendars as mcal

ET = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")

# Singleton calendar — construction is expensive; cache it.
_CALENDAR = mcal.get_calendar("XNYS")


@lru_cache(maxsize=4)
def _schedule(start: date, end: date) -> pd.DataFrame:
    """Return the market schedule DataFrame for a date range (cached by endpoints)."""
    sched = _CALENDAR.schedule(
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        tz="UTC",
    )
    return sched


def trading_days(start: date, end: date) -> list[date]:
    """Return all trading days in [start, end], inclusive.

    Excludes weekends and NYSE holidays. Half days are included.
    """
    sched = _schedule(start, end)
    return [pd.Timestamp(idx).date() for idx in sched.index]


def session_times(d: date) -> tuple[datetime, datetime]:
    """Return (open, close) for trading day ``d`` as UTC-aware datetimes.

    Half days return 13:00 ET close (18:00 UTC in winter, 17:00 UTC in summer).
    Raises KeyError if ``d`` is not a trading day.
    """
    sched = _schedule(d, d)
    if sched.empty:
        raise KeyError(f"{d} is not a trading day")
    row = sched.iloc[0]
    # pandas_market_calendars returns UTC Timestamps in the schedule
    open_utc: datetime = row["market_open"].to_pydatetime()
    close_utc: datetime = row["market_close"].to_pydatetime()
    if open_utc.tzinfo is None:
        open_utc = open_utc.replace(tzinfo=UTC)
    if close_utc.tzinfo is None:
        close_utc = close_utc.replace(tzinfo=UTC)
    return open_utc, close_utc


def is_trading_day(d: date) -> bool:
    """True if ``d`` is a NYSE trading day."""
    try:
        session_times(d)
        return True
    except KeyError:
        return False
