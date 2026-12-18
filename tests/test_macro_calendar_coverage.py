"""Macro blackout calendar coverage guard.

The FOMC/CPI/NFP lists in app/orb_utilities.py are hand-maintained. Past their covered
end the blackout silently stops applying, so CI fails once today is within
MACRO_CALENDAR_WARN_DAYS of it (forcing an update), and the worker alerts at session start.
"""
from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

import pytest

from app import orb_utilities, orb_worker
from app.orb_utilities import (
    CPI_RELEASE_DATES,
    FOMC_ANNOUNCEMENT_DATES,
    MACRO_CALENDAR_WARN_DAYS,
    NFP_RELEASE_DATES,
    macro_calendar_coverage_end,
)


def test_coverage_end_is_earliest_last_listed_date():
    end = macro_calendar_coverage_end()
    assert end == min(max(FOMC_ANNOUNCEMENT_DATES), max(CPI_RELEASE_DATES),
                      max(NFP_RELEASE_DATES))
    for dates in (FOMC_ANNOUNCEMENT_DATES, CPI_RELEASE_DATES, NFP_RELEASE_DATES):
        assert max(dates) >= end


def test_coverage_end_uses_min_of_list_ends():
    with patch.object(orb_utilities, "FOMC_ANNOUNCEMENT_DATES", frozenset({date(2031, 3, 5)})), \
         patch.object(orb_utilities, "CPI_RELEASE_DATES", frozenset({date(2031, 9, 9)})), \
         patch.object(orb_utilities, "NFP_RELEASE_DATES", frozenset({date(2031, 6, 6)})):
        assert macro_calendar_coverage_end() == date(2031, 3, 5)


def test_macro_calendar_not_expiring() -> None:
    """FAILS once today is within MACRO_CALENDAR_WARN_DAYS of the coverage end.

    Fix: add the next year's FOMC, CPI and NFP dates to app/orb_utilities.py from the
    official schedules (see tests/test_macro_calendar_official.py), never by extending
    this window.
    """
    end = macro_calendar_coverage_end()
    assert date.today() + timedelta(days=MACRO_CALENDAR_WARN_DAYS) < end, (
        f"macro blackout calendar coverage ends {end}: add the next year's dates"
    )


@pytest.fixture(autouse=True)
def _reset_alerted():
    orb_worker._macro_calendar_alerted.clear()
    yield
    orb_worker._macro_calendar_alerted.clear()


def test_worker_alerts_once_when_expiring():
    end = macro_calendar_coverage_end()
    session_date = end - timedelta(days=MACRO_CALENDAR_WARN_DAYS - 1)
    with patch("app.alerting.fire") as fire, patch.object(orb_worker, "logger") as log:
        orb_worker._check_macro_calendar_coverage(session_date)
        orb_worker._check_macro_calendar_coverage(session_date)   # same session: no repeat
    fire.assert_called_once()
    assert fire.call_args.args[0] == "macro_calendar_expiring"
    log.error.assert_called_once()
    assert log.error.call_args.args[0].startswith("macro_calendar_expiring end=")


def test_worker_silent_when_coverage_far():
    end = macro_calendar_coverage_end()
    with patch("app.alerting.fire") as fire, patch.object(orb_worker, "logger") as log:
        orb_worker._check_macro_calendar_coverage(
            end - timedelta(days=MACRO_CALENDAR_WARN_DAYS + 1)
        )
    fire.assert_not_called()
    log.error.assert_not_called()


def test_worker_check_never_raises():
    with patch.object(orb_utilities, "macro_calendar_coverage_end", side_effect=ValueError):
        orb_worker._check_macro_calendar_coverage(date(2031, 1, 2))
