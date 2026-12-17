"""Historical FOMC / CPI / NFP dates used by the backtest macro blackout."""

from __future__ import annotations

from datetime import date

import pytest

from backtest.macro_calendar import (
    HISTORICAL_CPI_DATES,
    HISTORICAL_FOMC_DATES,
    HISTORICAL_NFP_DATES,
    macro_blackout_event,
)


@pytest.mark.parametrize("d", [
    date(2016, 12, 14),  # first hike after 2015 lift-off
    date(2018, 12, 19),  # December 2018 hike
    date(2019, 7, 31),   # first cut since 2008
    date(2022, 3, 16),   # 2022 lift-off
    date(2022, 6, 15),   # 75 bp
    date(2023, 2, 1),
])
def test_well_known_fomc_decision_days(d: date) -> None:
    assert d in HISTORICAL_FOMC_DATES
    assert macro_blackout_event(d) == "FOMC_ANNOUNCEMENT_DAY"


def test_unscheduled_fomc_actions_excluded() -> None:
    # the live list is the published schedule; emergency actions were not known in advance
    for d in (date(2020, 3, 3), date(2019, 10, 11), date(2020, 3, 23)):
        assert d not in HISTORICAL_FOMC_DATES


def test_known_cpi_and_nfp_days() -> None:
    assert macro_blackout_event(date(2022, 6, 10)) == "CPI_RELEASE_DAY"   # 8.6 % print
    assert macro_blackout_event(date(2022, 11, 10)) == "CPI_RELEASE_DAY"
    assert macro_blackout_event(date(2020, 5, 8)) == "NFP_RELEASE_DAY"    # April 2020 payrolls
    assert date(2020, 5, 11) not in HISTORICAL_NFP_DATES  # ALFRED correction vintage
    assert date(2022, 2, 8) not in HISTORICAL_CPI_DATES  # seasonal-factor vintage


def test_precedence_matches_live_fomc_before_cpi() -> None:
    d = date(2016, 3, 16)  # FOMC and CPI on the same day
    assert d in HISTORICAL_FOMC_DATES and d in HISTORICAL_CPI_DATES
    assert macro_blackout_event(d) == "FOMC_ANNOUNCEMENT_DAY"


def test_counts_and_weekdays() -> None:
    for yr in range(2016, 2024):
        assert sum(d.year == yr for d in HISTORICAL_FOMC_DATES) == 8
        assert sum(d.year == yr for d in HISTORICAL_CPI_DATES) == 12
        assert sum(d.year == yr for d in HISTORICAL_NFP_DATES) == 12
        for m in range(1, 13):
            assert sum(d.year == yr and d.month == m for d in HISTORICAL_CPI_DATES) == 1
            assert sum(d.year == yr and d.month == m for d in HISTORICAL_NFP_DATES) == 1
    sunday = {d for d in HISTORICAL_FOMC_DATES if d.weekday() >= 5}
    assert sunday == {date(2020, 3, 15)}  # replaced the 17-18 March 2020 meeting
    assert all(d.weekday() < 5 for d in HISTORICAL_CPI_DATES | HISTORICAL_NFP_DATES)


def test_live_dates_still_win_and_ordinary_days_clear() -> None:
    assert macro_blackout_event(date(2026, 12, 9)) == "FOMC_ANNOUNCEMENT_DAY"
    assert macro_blackout_event(date(2026, 12, 10)) == "CPI_RELEASE_DAY"
    assert macro_blackout_event(date(2022, 3, 1)) is None


def test_backtest_reads_live_constants_for_every_live_day() -> None:
    """Live covers 2026-27; the backtest must agree with it on every day there."""
    from datetime import timedelta

    from app.orb_utilities import is_macro_blackout_day

    historical = HISTORICAL_FOMC_DATES | HISTORICAL_CPI_DATES | HISTORICAL_NFP_DATES
    assert max(historical) < date(2024, 1, 1)  # no overlap with the live sets
    d = date(2026, 1, 1)
    while d <= date(2027, 12, 31):
        assert macro_blackout_event(d) == is_macro_blackout_day(d), d
        d += timedelta(days=1)
