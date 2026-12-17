"""Macro blackout dates must equal the official published schedules.

Regression (2026-12-17): every FOMC decision day was one day late (the first day of the
meeting + 1, and April 29 as May 7), so the blackout hit the wrong sessions; five 2027
CPI/NFP dates were also wrong. Pinned to the sources, verified 2026-12-17:
  FOMC  https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
        (decision = second day of each meeting, 2 PM ET statement)
  CPI   https://www.bls.gov/schedule/news_release/cpi.htm
  NFP   https://www.bls.gov/schedule/news_release/empsit.htm
When an agency changes a date, update both the code and this file from the source.
"""
from __future__ import annotations

from datetime import date

from app.orb_utilities import (
    CPI_RELEASE_DATES,
    FOMC_ANNOUNCEMENT_DATES,
    NFP_RELEASE_DATES,
    is_macro_blackout_day,
)

FOMC_OFFICIAL = {
    # 2026: Jan 27-28, Mar 17-18, Apr 28-29, Jun 16-17, Jul 28-29, Sep 15-16, Oct 27-28, Dec 8-9
    date(2026, 1, 28), date(2026, 3, 18), date(2026, 4, 29), date(2026, 6, 17),
    date(2026, 7, 29), date(2026, 9, 16), date(2026, 10, 28), date(2026, 12, 9),
    # 2027 (tentative): Jan 26-27, Mar 16-17, Apr 27-28, Jun 8-9, Jul 27-28, Sep 14-15,
    # Oct 26-27, Nov 16-17 — no December meeting
    date(2027, 1, 27), date(2027, 3, 17), date(2027, 4, 28), date(2027, 6, 9),
    date(2027, 7, 28), date(2027, 9, 15), date(2027, 10, 27), date(2027, 11, 17),
}

# BLS pages list Nov 2026 onward; earlier 2026 releases are in the past.
CPI_OFFICIAL_FROM_NOV_2026 = {
    date(2026, 11, 10), date(2026, 12, 10),
    date(2027, 1, 13), date(2027, 2, 11), date(2027, 3, 10), date(2027, 4, 13),
    date(2027, 5, 12), date(2027, 6, 10), date(2027, 7, 14), date(2027, 8, 11),
    date(2027, 9, 14), date(2027, 10, 14), date(2027, 11, 10), date(2027, 12, 10),
}
NFP_OFFICIAL_FROM_NOV_2026 = {
    date(2026, 11, 6), date(2026, 12, 4),
    date(2027, 1, 8), date(2027, 2, 5), date(2027, 3, 5), date(2027, 4, 2),
    date(2027, 5, 7), date(2027, 6, 4), date(2027, 7, 2), date(2027, 8, 6),
    date(2027, 9, 3), date(2027, 10, 8), date(2027, 11, 5), date(2027, 12, 3),
}
_NOV_2026 = date(2026, 11, 1)


def test_fomc_matches_federal_reserve_calendar() -> None:
    assert FOMC_ANNOUNCEMENT_DATES == FOMC_OFFICIAL


def test_fomc_decision_days_are_tuesday_or_wednesday_second_meeting_day() -> None:
    # Two-day meetings run Tue-Wed; the statement is on the Wednesday.
    assert {d.weekday() for d in FOMC_ANNOUNCEMENT_DATES} == {2}


def test_cpi_matches_bls_schedule() -> None:
    assert {d for d in CPI_RELEASE_DATES if d >= _NOV_2026} == CPI_OFFICIAL_FROM_NOV_2026


def test_nfp_matches_bls_schedule() -> None:
    assert {d for d in NFP_RELEASE_DATES if d >= _NOV_2026} == NFP_OFFICIAL_FROM_NOV_2026


def test_next_blackouts_hit_the_right_sessions() -> None:
    assert is_macro_blackout_day(date(2027, 1, 27)) == "FOMC_ANNOUNCEMENT_DAY"
    assert is_macro_blackout_day(date(2027, 1, 29)) is None       # old, wrong FOMC date
    assert is_macro_blackout_day(date(2027, 10, 8)) == "NFP_RELEASE_DAY"
    assert is_macro_blackout_day(date(2027, 10, 1)) is None       # old, wrong NFP date
