"""AR-003/P5. Calendar review is not a cancellation or sell authorization."""

from datetime import datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas_market_calendars as calendars

ET = ZoneInfo("America/New_York")


@lru_cache(maxsize=128)
def session_twenty(entry_day):
    sessions = calendars.get_calendar("NYSE").schedule(
        start_date=entry_day, end_date=entry_day + timedelta(days=60)
    )
    if len(sessions) < 20 or sessions.index[0].date() != entry_day:
        raise ValueError("Entry does not identify an exchange session")
    return sessions.market_close.iloc[19].to_pydatetime()


def review(first_fill: datetime, now: datetime):
    if first_fill.tzinfo is None or now.tzinfo is None or now < first_fill:
        raise ValueError("Invalid execution timestamp")
    close = session_twenty(first_fill.astimezone(ET).date())
    if now >= close:
        return "SESSION_20_OVERDUE"
    if now.astimezone(ET).date() == close.astimezone(ET).date():
        return "SESSION_20_REVIEW_REQUIRED"
    return None


def reviewed_remainder(*, filled: Decimal, owned: Decimal, stops, open_sells):
    """P5: review quantity only. Caller corroborates order fills with activities."""
    if not all(v.is_finite() and v >= 0 and v == int(v) for v in (filled, owned)):
        return "EXIT_OWNERSHIP_UNKNOWN", 0
    ids = set()
    allocated = sold = Decimal(0)
    for native_id, state, requested, executed in stops:
        if (
            not native_id
            or native_id in ids
            or not all(v.is_finite() and v == int(v) for v in (requested, executed))
            or not 0 <= executed <= requested
            or requested <= 0
        ):
            return "EXIT_STOP_EVIDENCE_UNKNOWN", 0
        if state == "filled" and requested != executed:
            return "EXIT_STOP_EVIDENCE_UNKNOWN", 0
        ids.add(native_id)
        sold += executed
        allocated += requested
    if allocated != filled or owned != filled - sold:
        return "EXIT_OWNERSHIP_CONFLICT", 0
    if set(open_sells) - ids:
        return "EXIT_EXTERNAL_SELL", 0
    if open_sells or any(state not in {"filled", "canceled"} for _, state, _, _ in stops):
        return "EXIT_STOP_NOT_TERMINAL", 0
    return ("EXIT_FLAT", 0) if not owned else ("EXIT_REMAINDER_VERIFIED", int(owned))
