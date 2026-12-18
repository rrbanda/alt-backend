"""Run-time budgeting: the finish-time projection (WorkBudget) and the measured
seconds per arm-day (ArmDayRate) behind the up-front estimate."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from backtest.experiment_runner.common import LABEL, DeadlineExceeded, _write_json, logger

PROJECTION_MIN_DAYS = 5    # simulated days before the finish-time projection is trusted
PROJECTION_SAFETY = 1.10   # margin on the projected remaining time


class WorkBudget:
    """Finish-time projection over every engine run a claim still needs.

    With two ambiguity modes a claim runs up to four arms (baseline + variant per mode,
    minus cached baselines), roughly double the v1.4 work. Each simulated day the runner
    projects ``now + remaining_days * seconds_per_day * PROJECTION_SAFETY`` (rate measured
    over all days simulated so far in this claim, across arms and modes) and aborts with
    DeadlineExceeded as soon as the projection passes the deadline, instead of burning
    the night and dying at the deadline. ``days`` = trading days of the window; progress
    inside a run is the position of the simulated date in that list, so days the engine
    skips (macro blackout, no candidates) do not distort the rate.
    """

    def __init__(self, *, deadline: datetime, now: Callable[[], datetime], days: list[date],
                 runs: int) -> None:
        self.deadline, self.now, self.days = deadline, now, days
        self.total = len(days) * max(runs, 0)
        self.completed_runs = 0
        self.started: datetime | None = None

    def start_run(self) -> None:
        if self.started is None:
            self.started = self.now()

    def finish_run(self) -> None:
        self.completed_runs += 1

    def done_units(self, d: date) -> int:
        import bisect  # noqa: PLC0415
        return self.completed_runs * len(self.days) + bisect.bisect_left(self.days, d)

    def projected_finish(self, d: date) -> datetime | None:
        """Projected end of all remaining runs, or None before PROJECTION_MIN_DAYS."""
        if self.started is None:
            return None
        done = self.done_units(d)
        if done < PROJECTION_MIN_DAYS:
            return None
        t = self.now()
        per_day = (t - self.started).total_seconds() / done
        remaining = max(self.total - done, 0) * per_day * PROJECTION_SAFETY
        return t + timedelta(seconds=remaining)

    def check(self, d: date) -> None:
        proj = self.projected_finish(d)
        if proj is not None and proj > self.deadline:
            done = self.done_units(d)
            raise DeadlineExceeded(
                f"projected finish {proj.isoformat()} is after the deadline "
                f"{self.deadline.isoformat()} ({done}/{self.total} arm-days done at sim day "
                f"{d}); aborted early")


RATE_FILE = "arm-day-rate.json"
RATE_ENV = "EXPERIMENT_SECONDS_PER_ARM_DAY"  # seed / override for the up-front estimate


@dataclass
class ArmDayRate:
    """Measured wall-clock seconds per simulated arm-day (one engine run over one trading
    day), persisted under runs_dir so the next claim can be estimated BEFORE it starts:
    ``days x runs x seconds_per_arm_day x PROJECTION_SAFETY`` where runs = corners
    (variants) + uncached baselines. Updated after every completed claim (mean of the old
    value and the new measurement); ``EXPERIMENT_SECONDS_PER_ARM_DAY`` overrides it."""
    seconds_per_arm_day: float | None = None

    @classmethod
    def load(cls, runs_dir: Path) -> ArmDayRate:
        env = os.environ.get(RATE_ENV, "").strip()
        if env:
            try:
                return cls(max(0.0, float(env)))
            except ValueError:
                logger.warning("%s=%r is not a number; ignored", RATE_ENV, env)
        try:
            raw = json.loads((runs_dir / RATE_FILE).read_text())
            return cls(float(raw["seconds_per_arm_day"]))
        except (OSError, ValueError, KeyError, TypeError):
            return cls()

    def estimate_seconds(self, days: int, runs: int) -> float | None:
        if self.seconds_per_arm_day is None:
            return None
        return days * runs * self.seconds_per_arm_day * PROJECTION_SAFETY

    def record(self, budget: WorkBudget, runs_dir: Path) -> None:
        units = budget.completed_runs * len(budget.days)
        if budget.started is None or units < PROJECTION_MIN_DAYS:
            return
        measured = max(0.0, (budget.now() - budget.started).total_seconds() / units)
        old = self.seconds_per_arm_day
        self.seconds_per_arm_day = measured if old is None else (old + measured) / 2
        _write_json(runs_dir / RATE_FILE, {"seconds_per_arm_day": self.seconds_per_arm_day,
                                           "last_measured": measured, "label": LABEL})
