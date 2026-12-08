"""Tests for backtest/calendar.py."""
from __future__ import annotations

from datetime import date

from backtest.calendar import is_trading_day, session_times, trading_days


def test_half_day_thanksgiving_2023() -> None:
    """2023-11-24 (day after Thanksgiving) is a half day — close at 13:00 ET."""
    d = date(2023, 11, 24)
    open_utc, close_utc = session_times(d)
    # 13:00 ET = 18:00 UTC in EST (UTC-5)
    assert close_utc.hour == 18
    assert close_utc.minute == 0
    assert close_utc.tzinfo is not None


def test_regular_day_closes_at_16_et() -> None:
    """A normal trading day closes at 16:00 ET (21:00 UTC in EST)."""
    d = date(2024, 1, 2)  # Tuesday, regular day
    _, close_utc = session_times(d)
    # 16:00 ET = 21:00 UTC (EST, UTC-5) or 20:00 UTC (EDT, UTC-4) in summer
    # January is EST
    assert close_utc.hour == 21
    assert close_utc.minute == 0


def test_regular_day_opens_at_930_et() -> None:
    """Normal day opens at 09:30 ET."""
    d = date(2024, 1, 2)
    open_utc, _ = session_times(d)
    # 09:30 ET = 14:30 UTC in EST
    assert open_utc.hour == 14
    assert open_utc.minute == 30


def test_dst_spring_forward_2024() -> None:
    """DST spring forward 2024-03-10: clocks go forward — market is at 09:30 ET = 13:30 UTC."""
    d = date(2024, 3, 11)  # First trading day on EDT (UTC-4)
    open_utc, close_utc = session_times(d)
    # 09:30 EDT = 13:30 UTC
    assert open_utc.hour == 13
    assert open_utc.minute == 30
    # 16:00 EDT = 20:00 UTC
    assert close_utc.hour == 20
    assert close_utc.minute == 0


def test_session_times_returns_utc_aware() -> None:
    d = date(2024, 6, 3)
    open_utc, close_utc = session_times(d)
    assert open_utc.tzinfo is not None
    assert close_utc.tzinfo is not None


def test_non_trading_day_raises() -> None:
    """Weekend raises KeyError."""
    import pytest
    d = date(2024, 1, 6)  # Saturday
    with pytest.raises(KeyError):
        session_times(d)


def test_holiday_raises() -> None:
    """Christmas Day 2024 (Wednesday) is a holiday."""
    import pytest
    d = date(2024, 12, 25)
    with pytest.raises(KeyError):
        session_times(d)


def test_trading_days_excludes_weekend() -> None:
    days = trading_days(date(2024, 1, 1), date(2024, 1, 7))
    weekdays = {d.weekday() for d in days}
    assert 5 not in weekdays  # Saturday
    assert 6 not in weekdays  # Sunday


def test_trading_days_excludes_new_years_2024() -> None:
    """2024-01-01 is a holiday; first trading day is 2024-01-02."""
    days = trading_days(date(2024, 1, 1), date(2024, 1, 5))
    dates_set = {d.isoformat() for d in days}
    assert "2024-01-01" not in dates_set
    assert "2024-01-02" in dates_set


def test_trading_days_includes_half_day() -> None:
    """2023-11-24 (Black Friday half day) is included in trading days."""
    days = trading_days(date(2023, 11, 20), date(2023, 11, 28))
    dates_set = {d.isoformat() for d in days}
    # Thanksgiving (2023-11-23) is a holiday — NOT in trading days
    assert "2023-11-23" not in dates_set
    # Black Friday (2023-11-24) is a half day — should be present
    assert "2023-11-24" in dates_set


def test_thanksgiving_2023_is_holiday() -> None:
    """2023-11-23 (Thanksgiving) is NOT a trading day."""
    days = trading_days(date(2023, 11, 20), date(2023, 11, 30))
    dates_set = {d.isoformat() for d in days}
    assert "2023-11-23" not in dates_set


def test_is_trading_day_true_for_weekday() -> None:
    assert is_trading_day(date(2024, 1, 2)) is True


def test_is_trading_day_false_for_weekend() -> None:
    assert is_trading_day(date(2024, 1, 6)) is False


def test_trading_days_start_inclusive() -> None:
    d = date(2024, 1, 2)
    days = trading_days(d, d)
    assert d in days


def test_trading_days_count_typical_week() -> None:
    """A typical full week should have 5 trading days."""
    days = trading_days(date(2024, 1, 8), date(2024, 1, 12))  # Mon–Fri, no holidays
    assert len(days) == 5
