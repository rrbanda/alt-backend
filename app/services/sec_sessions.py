"""Versioned SEC rule: the regular session strictly after filing day."""

from datetime import timedelta
from functools import lru_cache

import pandas_market_calendars as calendars


@lru_cache(maxsize=512)
def entry_window(filed):
    rows = calendars.get_calendar("NYSE").schedule(
        start_date=filed + timedelta(days=1), end_date=filed + timedelta(days=16)
    )
    if rows.empty:
        raise ValueError("Missing NYSE entry session")
    row = rows.iloc[0]
    return row.market_open.to_pydatetime(), row.market_close.to_pydatetime()
