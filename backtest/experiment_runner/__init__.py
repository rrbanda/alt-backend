"""Experiment runner — the alt-backend side of the alt-agi experiment loop.

Flow per invocation (contract /tmp/experiment-loop-contract.md v1 + v1.1):
  publish catalog → claim (204 → nothing to do) → baseline + variant backtests over the
  claimed window (primary or replication) → per-arm metrics for full / in-sample /
  out-of-sample → POST runner-result. Any exception or the hard deadline → POST
  runner-failure (alt-agi requeues by attempts).

The engine must be a clean checkout at origin/main (ops/experiment-nightly.sh keeps a
dedicated worktree; ``pinned_engine_ref`` re-checks before anything is claimed) and
``engine_ref`` is its full 40-hex sha (provenance only). ``engine_digest`` (contract v1.4,
backtest/engine_digest.py) pins the code + environment + data that produce the numbers;
alt-agi compares it across primary and replication, and the baseline cache is keyed by
(engine_digest, baseline_digest, window). The runner never decides a verdict; alt-agi
computes p-values, deltas and verdicts.
Contract v1.5/v1.6: every arm runs at each fidelity-bracket corner of
``experiment_catalog.corner_set`` (feature-detected from the engine: v1.6 corners
"amb=…|fill=…|exit=…|agi=…", 2 or 3 per claim; v1.5 engines the two ambiguity modes) and
the result carries ``modes`` keyed by corner name; top-level ``arms`` = the first
(all-pessimistic / conservative) corner. The baseline cache key includes the corner. An
up-front estimate (measured seconds per arm-day x days x runs, ``ArmDayRate``) refuses a
claim that cannot fit before the deadline, and a finish-time projection (WorkBudget)
aborts early when a running claim falls behind.
Contract v1.7 forward confirmation: the claim body lists the phases this runner can run
(``{"phases": ["primary", "replication", "forward"]}``; "forward" only with market-data
credentials). A forward claim re-tests a merged promotion on the sessions traded since
the merge: bars for that window are downloaded into FORWARD_DATA_DIR
(backtest/forward_data.py, same downloader / manifest / fingerprinting, never
backtest_data/), then baseline (the old values) vs variant (the promoted values) run at
every required corner with the CURRENT engine (this clean origin/main checkout) in a
child process bound to the forward cache, sized at the experiment's pinned equity (pinned
at the first forward claim when absent), and the result is posted with phase "forward".
Results are BAR_MODELED. Never writes BACKTEST_DATA_DIR; runs go under
BACKTEST_RUNS_DIR (default backtest_runs/experiments/).

Package layout (split from the former single module; every name it defined or imported
is re-exported here, so ``from backtest.experiment_runner import X`` and
``patch("backtest.experiment_runner.X")`` keep working):

* ``common``   — shared constants (REPO_ROOT, ET, LABEL, STATE_DIR, ...), exceptions,
  the package logger and ``_write_json``;
* ``client``   — AltAgiClient, AltAgiHTTPError, is_transient;
* ``claims``   — Claim, parse_claim, split_dates, phase_dir, ClaimError, SAFE_ID, PHASES;
* ``digests``  — engine ref (clean checkout), data / baseline digests, baseline cache key;
* ``schedule`` — quiet hours, deadlines, the nightly window;
* ``equity``   — live account equity and the per-experiment equity pin;
* ``budget``   — WorkBudget (finish-time projection) and ArmDayRate (up-front estimate);
* ``arms``     — run_arm, compute_arms, check_modes;
* ``pinned``   — replications in a pinned worktree (run_pinned_arms);
* ``forward``  — v1.7 forward confirmation (download + arms in child processes);
* ``runner``   — RunnerDeps, execute_claim, run_arm_request (``experiment-arm``),
  persisted results and run_once.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import subprocess
import sys as _sys
import time
import types as _types
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from backtest.config import RunConfig, config_hash
from backtest.engine_digest import data_digest as compute_data_digest
from backtest.engine_digest import engine_digest as compute_engine_digest
from backtest.experiment_catalog import (
    PESSIMISTIC_CORNER,
    Corner,
    build_catalog,
    build_run_config,
    corner_set,
    engine_features,
    forward_arm_overrides,
    validate_overrides,
    validate_playbook,
)
from backtest.experiment_metrics import (  # noqa: F401 — re-exported
    PROFIT_FACTOR_CAP,
    arm_metrics,
    daily_series,
    segment_metrics,
)
from backtest.experiment_runner import (
    arms,
    budget,
    claims,
    client,
    common,
    digests,
    equity,
    forward,
    pinned,
    runner,
    schedule,
)
from backtest.experiment_runner.arms import (
    _CORNER_NAME as _CORNER_NAME,
)
from backtest.experiment_runner.arms import (
    MAX_CORNERS,
    OPTIONAL_PART_KEYS,
    PART_KEYS,
    ArmStats,
    check_modes,
    compute_arms,
    run_arm,
)
from backtest.experiment_runner.arms import (
    _default_candidates as _default_candidates,
)
from backtest.experiment_runner.arms import (
    _default_engine as _default_engine,
)
from backtest.experiment_runner.arms import (
    _minute_symbols as _minute_symbols,
)
from backtest.experiment_runner.arms import (
    _v15_mode as _v15_mode,
)
from backtest.experiment_runner.arms import (
    _window_days as _window_days,
)
from backtest.experiment_runner.budget import (
    PROJECTION_MIN_DAYS,
    PROJECTION_SAFETY,
    RATE_ENV,
    RATE_FILE,
    ArmDayRate,
    WorkBudget,
)
from backtest.experiment_runner.claims import (
    LEGACY_PHASES,
    PHASES,
    SAFE_ID,
    Claim,
    ClaimError,
    claim_ids,
    parse_claim,
    phase_dir,
    split_dates,
)
from backtest.experiment_runner.claims import (
    _d as _d,
)
from backtest.experiment_runner.client import (
    PROOF_CARD_MARKER,
    AltAgiClient,
    AltAgiHTTPError,
    is_transient,
)
from backtest.experiment_runner.client import (
    _p as _p,
)
from backtest.experiment_runner.common import (
    ET,
    LABEL,
    RC_IDLE,
    REPO_ROOT,
    STATE_DIR,
    TOKEN_ENV,
    CandidateFn,
    DeadlineExceeded,
    Engine,
    EquityPinMissing,
    EquityUnavailable,
    ReasonedFailure,
    WindowTooLong,
    logger,
)
from backtest.experiment_runner.common import (
    _write_json as _write_json,
)
from backtest.experiment_runner.digests import (
    _SHA40 as _SHA40,
)
from backtest.experiment_runner.digests import (
    _SHA64 as _SHA64,
)
from backtest.experiment_runner.digests import (
    _TRADE_KEYS as _TRADE_KEYS,
)
from backtest.experiment_runner.digests import (
    UncleanCheckout,
    baseline_cache_key,
    baseline_digest,
    data_manifest_digest,
    describe_ref,
    pinned_engine_ref,
)
from backtest.experiment_runner.digests import (
    _dump_days as _dump_days,
)
from backtest.experiment_runner.digests import (
    _git as _git,
)
from backtest.experiment_runner.digests import (
    _load_days as _load_days,
)
from backtest.experiment_runner.equity import (
    EQUITY_KEY_ENV,
    EQUITY_PATH,
    EQUITY_PIN_DIR,
    EQUITY_URL_ENV,
    fetch_live_equity,
    load_equity_pin,
    parse_account_equity,
    resolve_account_equity,
)
from backtest.experiment_runner.equity import (
    _default_pin_dir as _default_pin_dir,
)
from backtest.experiment_runner.equity import (
    _pin_path as _pin_path,
)
from backtest.experiment_runner.forward import (
    FORWARD_CREDENTIAL_ENVS,
    ForwardDataUnavailable,
    forward_capable,
    run_forward_arms,
    run_forward_download,
)
from backtest.experiment_runner.forward import (
    _default_forward_dir as _default_forward_dir,
)
from backtest.experiment_runner.forward import (
    _forward_part as _forward_part,
)
from backtest.experiment_runner.forward import (
    _research_root as _research_root,
)
from backtest.experiment_runner.pinned import (
    ARM_REQUEST,
    ARM_RESULT,
    PINNED_MAX_AGE_DAYS,
    Pin,
    PinError,
    claim_pin,
    ensure_pinned_worktree,
    prune_pinned_worktrees,
    run_pinned_arms,
)
from backtest.experiment_runner.pinned import (
    _child_budget as _child_budget,
)
from backtest.experiment_runner.pinned import (
    _claim_request as _claim_request,
)
from backtest.experiment_runner.pinned import (
    _is_ancestor_of_main as _is_ancestor_of_main,
)
from backtest.experiment_runner.pinned import (
    _tree_at as _tree_at,
)
from backtest.experiment_runner.runner import (
    CLAIM_TTL_HOURS,
    EXPIRED,
    PENDING,
    POSTED,
    REJECTED,
    RunnerDeps,
    claim_phases,
    execute_claim,
    post_persisted,
    repost_pending,
    result_path,
    run_arm_request,
    run_once,
)
from backtest.experiment_runner.runner import (
    _report_failure as _report_failure,
)
from backtest.experiment_runner.schedule import (
    MIN_RUN_MINUTES,
    NIGHTLY_START,
    QUIET_END,
    QUIET_START,
    full_night_seconds,
    in_quiet_hours,
    next_deadline,
    next_quiet_start,
    parse_deadline_hhmm,
    too_close_to_deadline,
)
from backtest.experiment_runner.schedule import (
    _is_trading_day as _is_trading_day,
)

__all__ = [
    "ARM_REQUEST",
    "ARM_RESULT",
    "AltAgiClient",
    "AltAgiHTTPError",
    "Any",
    "ArmDayRate",
    "ArmStats",
    "CLAIM_TTL_HOURS",
    "Callable",
    "CandidateFn",
    "Claim",
    "ClaimError",
    "Corner",
    "DeadlineExceeded",
    "Decimal",
    "EQUITY_KEY_ENV",
    "EQUITY_PATH",
    "EQUITY_PIN_DIR",
    "EQUITY_URL_ENV",
    "ET",
    "EXPIRED",
    "Engine",
    "EquityPinMissing",
    "EquityUnavailable",
    "FORWARD_CREDENTIAL_ENVS",
    "ForwardDataUnavailable",
    "InvalidOperation",
    "LABEL",
    "LEGACY_PHASES",
    "MAX_CORNERS",
    "MIN_RUN_MINUTES",
    "NIGHTLY_START",
    "OPTIONAL_PART_KEYS",
    "PART_KEYS",
    "PENDING",
    "PESSIMISTIC_CORNER",
    "PHASES",
    "PINNED_MAX_AGE_DAYS",
    "POSTED",
    "PROFIT_FACTOR_CAP",
    "PROJECTION_MIN_DAYS",
    "PROJECTION_SAFETY",
    "PROOF_CARD_MARKER",
    "Path",
    "Pin",
    "PinError",
    "QUIET_END",
    "QUIET_START",
    "RATE_ENV",
    "RATE_FILE",
    "RC_IDLE",
    "REJECTED",
    "REPO_ROOT",
    "ReasonedFailure",
    "RunConfig",
    "RunnerDeps",
    "SAFE_ID",
    "STATE_DIR",
    "Sequence",
    "SimpleNamespace",
    "TOKEN_ENV",
    "UncleanCheckout",
    "WindowTooLong",
    "WorkBudget",
    "ZoneInfo",
    "arm_metrics",
    "baseline_cache_key",
    "baseline_digest",
    "build_catalog",
    "build_run_config",
    "check_modes",
    "claim_ids",
    "claim_phases",
    "claim_pin",
    "compute_arms",
    "compute_data_digest",
    "compute_engine_digest",
    "config_hash",
    "corner_set",
    "daily_series",
    "data_manifest_digest",
    "dataclass",
    "dataclasses",
    "date",
    "datetime",
    "describe_ref",
    "dtime",
    "engine_features",
    "ensure_pinned_worktree",
    "execute_claim",
    "fetch_live_equity",
    "field",
    "forward_arm_overrides",
    "forward_capable",
    "full_night_seconds",
    "hashlib",
    "httpx",
    "in_quiet_hours",
    "is_transient",
    "json",
    "load_equity_pin",
    "logger",
    "logging",
    "next_deadline",
    "next_quiet_start",
    "os",
    "parse_account_equity",
    "parse_claim",
    "parse_deadline_hhmm",
    "phase_dir",
    "pinned_engine_ref",
    "post_persisted",
    "prune_pinned_worktrees",
    "quote",
    "re",
    "repost_pending",
    "resolve_account_equity",
    "result_path",
    "run_arm",
    "run_arm_request",
    "run_forward_arms",
    "run_forward_download",
    "run_once",
    "run_pinned_arms",
    "segment_metrics",
    "split_dates",
    "subprocess",
    "time",
    "timedelta",
    "too_close_to_deadline",
    "validate_overrides",
    "validate_playbook",
]


class _PatchablePackage(_types.ModuleType):
    """Keeps patch targets of the former single module working.

    ``monkeypatch.setattr(er, "arm_metrics", ...)`` / ``patch("backtest.experiment_runner.X")``
    rebinds the name on this package; the code that uses it now lives in a submodule that
    bound the same object at import. Rebinding a name here therefore also rebinds it in
    every submodule whose global of that name is the very same object (and restoring the
    patch restores them), exactly as one module namespace behaved before the split."""

    def __setattr__(self, name: str, value: Any) -> None:
        old = self.__dict__.get(name, _MISSING)
        super().__setattr__(name, value)
        if old is _MISSING or name.startswith("__"):
            return
        for sub in _SUBMODULES:
            if sub.__dict__.get(name, _MISSING) is old:
                setattr(sub, name, value)


_MISSING = object()
_SUBMODULES = (arms, budget, claims, client, common, digests, equity, forward, pinned,
               runner, schedule)
_sys.modules[__name__].__class__ = _PatchablePackage
