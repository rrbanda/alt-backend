"""Shared constants, exceptions and helpers of the experiment runner package."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# One logger for the whole package, named like the former single module so log records
# (and any handler / filter keyed on the name) are unchanged.
logger = logging.getLogger("backtest.experiment_runner")

ET = ZoneInfo("America/New_York")
LABEL = "BAR_MODELED"
TOKEN_ENV = "ALT_AGI_EXPERIMENT_RUNNER_TOKEN"
# the repo root (backtest/experiment_runner/common.py -> parents[2])
REPO_ROOT = Path(__file__).resolve().parents[2]
RC_IDLE = 3  # run_once: nothing queued (204); the CLI exits 0

Engine = Callable[..., list[Any]]
CandidateFn = Callable[[date, Any], list[Any]]

# Replications' pinned worktrees and the per-experiment equity pins live here.
STATE_DIR = Path(os.environ.get("EXPERIMENT_STATE_DIR",
                                str(Path.home() / ".altoguarda" / "experiment-runner")))


class DeadlineExceeded(Exception):
    """The run hit its hard deadline (default 07:00 ET) and was aborted."""


class ReasonedFailure(Exception):
    """A failure with a machine-readable reason: the runner-failure ``error`` starts with
    ``<reason>`` (and ``key=value`` details) so alt-agi can react without parsing prose."""
    reason = "runner_error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details

    def failure_text(self) -> str:
        kv = " ".join(f"{k}={v}" for k, v in self.details.items())
        return f"{self.reason}{(' ' + kv) if kv else ''}: {self}"


class WindowTooLong(ReasonedFailure, DeadlineExceeded):
    """The claim's window cannot finish within even a full night (20:05 → deadline), so
    it would fail every night until its attempts run out."""
    reason = "window_too_long"


class EquityUnavailable(ReasonedFailure):
    """The live paper account equity could not be read, or is invalid / stale."""
    reason = "equity_unavailable"


class EquityPinMissing(ReasonedFailure):
    """A replication / forward run has no equity pinned by its primary."""
    reason = "equity_pin_missing"


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, sort_keys=True))
    os.replace(tmp, path)
