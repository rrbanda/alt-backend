"""Scheduling guards: live (quiet) hours, deadlines and the nightly window."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from datetime import time as dtime

from backtest.experiment_runner.common import ET

QUIET_START = dtime(7, 30)
QUIET_END = dtime(16, 15)
MIN_RUN_MINUTES = 30  # refuse to start with less time than this before the deadline


# ---------------------------------------------------------------------------
# Scheduling guards
# ---------------------------------------------------------------------------


def _is_trading_day(d: date) -> bool:
    from backtest.calendar import is_trading_day  # noqa: PLC0415
    return is_trading_day(d)


def in_quiet_hours(now: datetime, is_trading_day: Callable[[date], bool] = _is_trading_day,
                   ) -> bool:
    """True during 07:30–16:15 ET on NYSE trading days (the live worker's hours)."""
    et = now.astimezone(ET)
    return is_trading_day(et.date()) and QUIET_START <= et.time() < QUIET_END


def parse_deadline_hhmm(hhmm: str) -> dtime:
    """--deadline-et value; a deadline inside the live hours 07:30-16:15 is rejected."""
    try:
        h, m = (int(x) for x in hhmm.split(":"))
        t = dtime(h, m)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"deadline {hhmm!r} is not HH:MM") from exc
    if QUIET_START <= t < QUIET_END:
        raise ValueError(f"deadline {hhmm} is inside the live hours 07:30-16:15 ET")
    return t


def next_quiet_start(now: datetime,
                     is_trading_day: Callable[[date], bool] = _is_trading_day) -> datetime:
    """The next 07:30 ET on a NYSE trading day at or after now."""
    et = now.astimezone(ET)
    d = et.date()
    for _ in range(15):
        start = datetime.combine(d, QUIET_START, tzinfo=ET)
        if start >= et and is_trading_day(d):
            return start
        d += timedelta(days=1)
    return datetime.combine(d, QUIET_START, tzinfo=ET)  # pragma: no cover


def next_deadline(now: datetime, hhmm: str = "07:00", max_hours: float | None = None,
                  is_trading_day: Callable[[date], bool] = _is_trading_day) -> datetime:
    """min(next hhmm ET after now, next trading-day 07:30 ET, now + max_hours).

    The live-hours cap matters for a start between the requested deadline and 07:30
    (e.g. a launchd job fired on wake at 07:15): the next hhmm is tomorrow, the run
    must still stop before today's session.
    """
    t = parse_deadline_hhmm(hhmm)
    et = now.astimezone(ET)
    dl = et.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
    if dl <= et:
        dl += timedelta(days=1)
    dl = min(dl, next_quiet_start(et, is_trading_day))
    if max_hours is not None:
        dl = min(dl, et + timedelta(hours=max_hours))
    return dl


NIGHTLY_START = dtime(20, 5)  # launchd start (alt-infra host/experiment-runner), local = US/Eastern


def full_night_seconds(now: datetime, deadline: datetime) -> float:
    """The longest a claim could ever run: from the nightly 20:05 ET start to the
    deadline's clock time (at least what is left tonight)."""
    d = deadline.astimezone(ET)
    start = datetime.combine(d.date() - timedelta(days=1), NIGHTLY_START, tzinfo=ET)
    return max((d - start).total_seconds(), (deadline - now).total_seconds())


def too_close_to_deadline(now: datetime, deadline: datetime) -> bool:
    return deadline - now < timedelta(minutes=MIN_RUN_MINUTES)
