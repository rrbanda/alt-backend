"""Historical FOMC / CPI / NFP release dates for the backtest macro blackout (2016-2023).

The live blackout rule is ``app.orb_utilities.is_macro_blackout_day``: a session whose date
is an FOMC rate-decision announcement day, a CPI release day or an Employment Situation
(NFP) release day gets no new ORB entries (``app/orb_risk.py`` ``check_entry_allowed``).
The live date sets only cover 2026-2027, so over the 2016-2023 cache the rule never
fires. This module supplies the *historical* dates; ``macro_blackout_event`` applies the
same rule (date membership, same FOMC > CPI > NFP precedence) to live dates first, then to
these. Live semantics are unchanged.

Sources (retrieved 2026-12-17):

* FOMC — Board of Governors of the Federal Reserve System, FOMC historical materials
  https://www.federalreserve.gov/monetarypolicy/fomchistorical2016.htm ... fomchistorical2020.htm
  and https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm (2021-2023).
  Date = monetary-policy statement release (``monetaryYYYYMMDDa.htm``) of each
  *scheduled* meeting. Unscheduled actions are excluded because the live list is the
  published schedule, known in advance: 2019-10-11 (notation vote, balance sheet),
  2020-03-03 (emergency 50bp cut), 2020-03-23 / 2020-03-31 (facilities), 2020-08-27
  (framework statement). 2020-03-15 (Sunday) replaced the scheduled 17-18 March 2020
  meeting and is kept; being a Sunday it never affects a session.
* CPI — U.S. Bureau of Labor Statistics release dates as archived by ALFRED (St. Louis Fed),
  release 10 "Consumer Price Index":
  https://alfred.stlouisfed.org/release/downloaddates?rid=10
  The annual seasonal-factor revision vintages (2017-02-13, 2019-02-11, 2020-02-11,
  2021-02-08, 2022-02-08, 2023-02-10) are not CPI releases and are excluded.
  BLS archive: https://www.bls.gov/bls/news-release/cpi.htm
* NFP — BLS Employment Situation release dates as archived by ALFRED, release 50:
  https://alfred.stlouisfed.org/release/downloaddates?rid=50
  The 2020-05-11 vintage (a data correction) is excluded.
  BLS archive: https://www.bls.gov/bls/news-release/empsit.htm
"""

from __future__ import annotations

from datetime import date


def _dates(*isos: str) -> frozenset[date]:
    return frozenset(date.fromisoformat(s) for s in isos)


HISTORICAL_FOMC_DATES: frozenset[date] = _dates(
    "2016-01-27", "2016-03-16", "2016-04-27", "2016-06-15",
    "2016-07-27", "2016-09-21", "2016-11-02", "2016-12-14",
    "2017-02-01", "2017-03-15", "2017-05-03", "2017-06-14",
    "2017-07-26", "2017-09-20", "2017-11-01", "2017-12-13",
    "2018-01-31", "2018-03-21", "2018-05-02", "2018-06-13",
    "2018-08-01", "2018-09-26", "2018-11-08", "2018-12-19",
    "2019-01-30", "2019-03-20", "2019-05-01", "2019-06-19",
    "2019-07-31", "2019-09-18", "2019-10-30", "2019-12-11",
    "2020-01-29", "2020-03-15", "2020-04-29", "2020-06-10",
    "2020-07-29", "2020-09-16", "2020-11-05", "2020-12-16",
    "2021-01-27", "2021-03-17", "2021-04-28", "2021-06-16",
    "2021-07-28", "2021-09-22", "2021-11-03", "2021-12-15",
    "2022-01-26", "2022-03-16", "2022-05-04", "2022-06-15",
    "2022-07-27", "2022-09-21", "2022-11-02", "2022-12-14",
    "2023-02-01", "2023-03-22", "2023-05-03", "2023-06-14",
    "2023-07-26", "2023-09-20", "2023-11-01", "2023-12-13",
)

HISTORICAL_CPI_DATES: frozenset[date] = _dates(
    "2016-01-20", "2016-02-19", "2016-03-16", "2016-04-14", "2016-05-17", "2016-06-16",
    "2016-07-15", "2016-08-16", "2016-09-16", "2016-10-18", "2016-11-17", "2016-12-15",
    "2017-01-18", "2017-02-15", "2017-03-15", "2017-04-14", "2017-05-12", "2017-06-14",
    "2017-07-14", "2017-08-11", "2017-09-14", "2017-10-13", "2017-11-15", "2017-12-13",
    "2018-01-12", "2018-02-14", "2018-03-13", "2018-04-11", "2018-05-10", "2018-06-12",
    "2018-07-12", "2018-08-10", "2018-09-13", "2018-10-11", "2018-11-14", "2018-12-12",
    "2019-01-11", "2019-02-13", "2019-03-12", "2019-04-10", "2019-05-10", "2019-06-12",
    "2019-07-11", "2019-08-13", "2019-09-12", "2019-10-10", "2019-11-13", "2019-12-11",
    "2020-01-14", "2020-02-13", "2020-03-11", "2020-04-10", "2020-05-12", "2020-06-10",
    "2020-07-14", "2020-08-12", "2020-09-11", "2020-10-13", "2020-11-12", "2020-12-10",
    "2021-01-13", "2021-02-10", "2021-03-10", "2021-04-13", "2021-05-12", "2021-06-10",
    "2021-07-13", "2021-08-11", "2021-09-14", "2021-10-13", "2021-11-10", "2021-12-10",
    "2022-01-12", "2022-02-10", "2022-03-10", "2022-04-12", "2022-05-11", "2022-06-10",
    "2022-07-13", "2022-08-10", "2022-09-13", "2022-10-13", "2022-11-10", "2022-12-13",
    "2023-01-12", "2023-02-14", "2023-03-14", "2023-04-12", "2023-05-10", "2023-06-13",
    "2023-07-12", "2023-08-10", "2023-09-13", "2023-10-12", "2023-11-14", "2023-12-12",
)

HISTORICAL_NFP_DATES: frozenset[date] = _dates(
    "2016-01-08", "2016-02-05", "2016-03-04", "2016-04-01", "2016-05-06", "2016-06-03",
    "2016-07-08", "2016-08-05", "2016-09-02", "2016-10-07", "2016-11-04", "2016-12-02",
    "2017-01-06", "2017-02-03", "2017-03-10", "2017-04-07", "2017-05-05", "2017-06-02",
    "2017-07-07", "2017-08-04", "2017-09-01", "2017-10-06", "2017-11-03", "2017-12-08",
    "2018-01-05", "2018-02-02", "2018-03-09", "2018-04-06", "2018-05-04", "2018-06-01",
    "2018-07-06", "2018-08-03", "2018-09-07", "2018-10-05", "2018-11-02", "2018-12-07",
    "2019-01-04", "2019-02-01", "2019-03-08", "2019-04-05", "2019-05-03", "2019-06-07",
    "2019-07-05", "2019-08-02", "2019-09-06", "2019-10-04", "2019-11-01", "2019-12-06",
    "2020-01-10", "2020-02-07", "2020-03-06", "2020-04-03", "2020-05-08", "2020-06-05",
    "2020-07-02", "2020-08-07", "2020-09-04", "2020-10-02", "2020-11-06", "2020-12-04",
    "2021-01-08", "2021-02-05", "2021-03-05", "2021-04-02", "2021-05-07", "2021-06-04",
    "2021-07-02", "2021-08-06", "2021-09-03", "2021-10-08", "2021-11-05", "2021-12-03",
    "2022-01-07", "2022-02-04", "2022-03-04", "2022-04-01", "2022-05-06", "2022-06-03",
    "2022-07-08", "2022-08-05", "2022-09-02", "2022-10-07", "2022-11-04", "2022-12-02",
    "2023-01-06", "2023-02-03", "2023-03-10", "2023-04-07", "2023-05-05", "2023-06-02",
    "2023-07-07", "2023-08-04", "2023-09-01", "2023-10-06", "2023-11-03", "2023-12-08",
)


def macro_blackout_event(d: date) -> str | None:
    """Live blackout rule over live (2026-27) plus historical (2016-23) date sets.

    Returns the same event names, with the same precedence, as
    ``app.orb_utilities.is_macro_blackout_day``.
    """
    from app.orb_utilities import is_macro_blackout_day  # noqa: PLC0415

    live = is_macro_blackout_day(d)
    if live:
        return live
    if d in HISTORICAL_FOMC_DATES:
        return "FOMC_ANNOUNCEMENT_DAY"
    if d in HISTORICAL_CPI_DATES:
        return "CPI_RELEASE_DAY"
    if d in HISTORICAL_NFP_DATES:
        return "NFP_RELEASE_DAY"
    return None
