"""The runner loop: dependencies, ``execute_claim``, the ``experiment-arm`` entry point,
persisted results (post / re-post) and ``run_once``."""

from __future__ import annotations

import dataclasses
import json
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from backtest.engine_digest import engine_digest as compute_engine_digest
from backtest.experiment_catalog import Corner, build_catalog, corner_set, engine_features
from backtest.experiment_runner.arms import (
    OPTIONAL_PART_KEYS,
    PART_KEYS,
    _default_candidates,
    _default_engine,
    _minute_symbols,
    check_modes,
    compute_arms,
)
from backtest.experiment_runner.claims import (
    PHASES,
    SAFE_ID,
    Claim,
    ClaimError,
    _d,
    claim_ids,
    parse_claim,
    phase_dir,
)
from backtest.experiment_runner.client import AltAgiClient, AltAgiHTTPError, is_transient
from backtest.experiment_runner.common import (
    ET,
    LABEL,
    RC_IDLE,
    REPO_ROOT,
    CandidateFn,
    Engine,
    ReasonedFailure,
    _write_json,
    logger,
)
from backtest.experiment_runner.digests import (
    _SHA40,
    UncleanCheckout,
    data_manifest_digest,
    pinned_engine_ref,
)
from backtest.experiment_runner.equity import (
    _default_pin_dir,
    fetch_live_equity,
    resolve_account_equity,
)
from backtest.experiment_runner.forward import (
    FORWARD_CREDENTIAL_ENVS,
    _default_forward_dir,
    _forward_part,
    forward_capable,
    run_forward_arms,
    run_forward_download,
)
from backtest.experiment_runner.pinned import _tree_at, claim_pin, run_pinned_arms
from backtest.experiment_runner.schedule import (
    MIN_RUN_MINUTES,
    _is_trading_day,
    in_quiet_hours,
    too_close_to_deadline,
)


@dataclass
class RunnerDeps:
    engine: Engine = _default_engine
    base_candidates: CandidateFn = _default_candidates
    minute_symbols: Callable[[date], set[str] | None] | None = _minute_symbols
    now: Callable[[], datetime] = lambda: datetime.now(ET)
    engine_ref: Callable[[], str] = pinned_engine_ref
    data_digest: Callable[[], str | None] = data_manifest_digest
    engine_digest: Callable[[str | None], str] = compute_engine_digest
    pinned_arms: Callable[[Claim, Path, datetime], dict[str, Any]] = \
        lambda claim, runs_dir, deadline: run_pinned_arms(claim, runs_dir, deadline)
    is_trading_day: Callable[[date], bool] = _is_trading_day
    # contract v1.5/v1.6: the corners every arm of a claim runs at (from its overrides);
    # () = engine without brackets (one plain run, result provisional at alt-agi)
    corners: Callable[[Any], tuple[Corner, ...]] = \
        lambda overrides: corner_set(overrides, engine_features())
    # account scale: live paper equity source and the per-experiment pin directory
    fetch_equity: Callable[[datetime, Callable[[date], bool]], tuple[Decimal, str]] = \
        fetch_live_equity
    equity_pin_dir: Callable[[], Path] = lambda: _default_pin_dir()
    # contract v1.7 forward runs: separate bar cache, its download and the arms (both in
    # child processes bound to that cache; see backtest/forward_data.py)
    forward_data_dir: Callable[[], Path] = lambda: _default_forward_dir()
    forward_download: Callable[[Claim, Path, datetime], dict[str, Any]] = \
        lambda claim, fdir, deadline: run_forward_download(claim, fdir, deadline)
    forward_arms: Callable[[Claim, Path, datetime, Path], dict[str, Any]] = \
        lambda claim, runs_dir, deadline, fdir: run_forward_arms(claim, runs_dir, deadline, fdir)


def execute_claim(claim: Claim, *, runs_dir: Path, deadline: datetime,
                  deps: RunnerDeps, catalog_version: str,
                  require_clean: bool = True) -> dict[str, Any]:
    """Run both arms for a claim, persist and return the runner-result body.

    Primaries run on this clean origin/main checkout; replications run in a worktree
    pinned at the primary's engine_ref (``deps.pinned_arms``) so both phases use the
    same engine code. ``require_clean=False`` is only for the local ``--dry-run``."""
    t0 = time.monotonic()
    if claim.phase == "replication" and require_clean:
        claim_pin(claim)  # the engine pin is checked before anything else
    if claim.account_equity is None:
        eq, note = resolve_account_equity(
            claim, pin_dir=deps.equity_pin_dir(), now=deps.now(),
            is_trading_day=deps.is_trading_day,
            fetch=lambda: deps.fetch_equity(deps.now(), deps.is_trading_day))
        claim = dataclasses.replace(claim, account_equity=eq, equity_note=note)
    if claim.phase == "replication" and require_clean:
        part = deps.pinned_arms(claim, runs_dir, deadline)
    elif claim.phase == "forward":
        part = _forward_part(claim, runs_dir, deadline, deps)
    else:
        part = compute_arms(claim, runs_dir=runs_dir, deadline=deadline, deps=deps,
                            catalog_version=catalog_version, require_clean=require_clean)
    missing = [k for k in PART_KEYS if k not in part]
    if missing:
        raise ValueError(f"arm result missing {missing}")
    check_modes(part)
    body = {"claim_id": claim.claim_id, "phase": claim.phase,
            **{k: part[k] for k in PART_KEYS + OPTIONAL_PART_KEYS if k in part},
            "runtime_seconds": round(time.monotonic() - t0, 1), "label": LABEL}
    expires = claim.expires_at or (deps.now() + timedelta(hours=CLAIM_TTL_HOURS))
    _write_json(result_path(runs_dir, claim, PENDING), {
        "experiment_id": claim.experiment_id, "phase": claim.phase,
        "claim_expires_at": expires.isoformat(), "body": body})
    return body


def run_arm_request(request: Path, out: Path, deps: RunnerDeps | None = None) -> int:
    """``experiment-arm`` entry point, executed inside a pinned worktree: verifies this
    process imports the pinned tree's code at the requested sha, runs ``compute_arms``
    and writes ``{"ok": true, ...part}`` or ``{"ok": false, "error"}`` to ``out``."""
    try:
        req = json.loads(request.read_text())
        sha = str(req["engine_ref"])
        if Path.cwd().resolve() != REPO_ROOT:
            raise UncleanCheckout(f"imported backtest from {REPO_ROOT}, not the pinned tree "
                                  f"{Path.cwd().resolve()}")
        if not (_SHA40.match(sha) and _tree_at(REPO_ROOT, sha)):
            raise UncleanCheckout(f"pinned tree {REPO_ROOT} is not clean at {sha[:12]}")
        claim = Claim(experiment_id=str(req["experiment_id"]), claim_id=str(req["claim_id"]),
                      phase=str(req["phase"]), start=_d(req["start"], "start"),
                      end=_d(req["end"], "end"),
                      in_sample_end=_d(req["in_sample_end"], "in_sample_end"),
                      oos_start=_d(req["oos_start"], "oos_start"),
                      overrides=dict(req["overrides"]),
                      catalog_version=req.get("catalog_version"),
                      account_equity=(Decimal(str(req["account_equity"]))
                                      if req.get("account_equity") else None),
                      equity_note=str(req.get("equity_note") or ""),
                      baseline_overrides=(dict(req["baseline_overrides"])
                                          if req.get("baseline_overrides") is not None
                                          else None),
                      playbook=(dict(req["playbook"]) if req.get("playbook") else None))
        deps = dataclasses.replace(deps or RunnerDeps(), engine_ref=lambda: sha)
        part = compute_arms(claim, runs_dir=Path(req["runs_dir"]),
                            deadline=datetime.fromisoformat(req["deadline"]), deps=deps,
                            catalog_version=build_catalog(engine_ref=sha)["catalog_version"])
    except Exception as exc:  # noqa: BLE001 — reported to the parent runner
        logger.exception("pinned arm run failed")
        _write_json(out, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1
    _write_json(out, {"ok": True, **part})
    return 0


# ---------------------------------------------------------------------------
# Persisted results: post, and re-post after an alt-agi outage
# ---------------------------------------------------------------------------

CLAIM_TTL_HOURS = 24  # contract: claims expire after 24h (used if the claim omits it)
PENDING = "runner-result.pending.json"
POSTED = "runner-result.json"
REJECTED = "runner-result.rejected.json"
EXPIRED = "runner-result.expired.json"


def result_path(runs_dir: Path, claim: Claim, name: str) -> Path:
    return runs_dir / claim.experiment_id / phase_dir(claim) / name


def post_persisted(client: AltAgiClient, pending: Path) -> None:
    """POST one persisted result; on success rename it to runner-result.json, on a
    definitive rejection (4xx other than 408/429) to .rejected.json. Transient errors
    (network, timeout, 5xx, 408, 429) propagate and the file stays pending."""
    env = json.loads(pending.read_text())
    try:
        client.post_result(str(env["experiment_id"]), env["body"])
    except AltAgiHTTPError as exc:
        if exc.definitive:
            os.replace(pending, pending.with_name(REJECTED))
        raise
    os.replace(pending, pending.with_name(POSTED))


def repost_pending(client: AltAgiClient, runs_dir: Path, now: datetime) -> int:
    """Re-post results persisted while alt-agi was unreachable (unexpired claims only).

    Returns how many were posted. Raises (httpx.TransportError, or AltAgiHTTPError with
    a transient status) if alt-agi is still unreachable or overloaded — the caller must
    not claim new work then.
    """
    posted = 0
    for pending in sorted(runs_dir.glob(f"*/*/{PENDING}")):
        try:
            env = json.loads(pending.read_text())
            exp_id, phase = str(env["experiment_id"]), str(env["phase"])
            expires = datetime.fromisoformat(str(env["claim_expires_at"]))
            if not (SAFE_ID.match(exp_id) and phase in PHASES and expires.tzinfo):
                raise ValueError("bad pending envelope")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            logger.error("unreadable pending result %s: %s", pending, exc)
            os.replace(pending, pending.with_name(REJECTED))
            continue
        if expires <= now:
            logger.warning("claim for %s/%s expired before its result was posted", exp_id,
                           phase)
            os.replace(pending, pending.with_name(EXPIRED))
            continue
        try:
            post_persisted(client, pending)
        except AltAgiHTTPError as exc:
            if not exc.definitive:
                raise
            logger.error("persisted result for %s/%s rejected: %s", exp_id, phase, exc)
            continue
        logger.info("re-posted persisted result for %s/%s", exp_id, phase)
        posted += 1
    return posted


def claim_phases(requested: Sequence[str] | None = None,
                 capable: Callable[[], bool] = forward_capable) -> list[str]:
    """Phases this runner lists in its claim (v1.7): every phase it implements, minus
    "forward" when it cannot download forward bars (no market-data credentials)."""
    phases = [p for p in (requested or PHASES) if p in PHASES]
    if "forward" in phases and not capable():
        logger.warning("forward runs need %s; not claiming forward windows",
                       "/".join(FORWARD_CREDENTIAL_ENVS))
        phases.remove("forward")
    return phases


def run_once(client: AltAgiClient, *, runs_dir: Path, deadline: datetime,
             deps: RunnerDeps | None = None,
             phases: Sequence[str] | None = None) -> int:
    """Re-post persisted results, publish catalog, claim one experiment and run it.

    ``phases``: the claim body's phases (v1.7; default every phase this runner can run,
    see ``claim_phases``). Nothing claimable for them → RC_IDLE.

    Returns 0 experiment run and posted, 1 the claimed experiment failed (reported) or
    alt-agi became unreachable, 2 refused (live hours, < MIN_RUN_MINUTES before the
    deadline, the engine checkout is not clean at origin/main, or alt-agi unreachable
    with results still pending), RC_IDLE nothing queued (204).
    """
    deps = deps or RunnerDeps()
    now = deps.now()
    if in_quiet_hours(now, deps.is_trading_day):
        logger.error("refusing to run during 07:30-16:15 ET on a trading day")
        return 2
    if too_close_to_deadline(now, deadline):
        logger.error("refusing to start: less than %d minutes before the deadline %s",
                     MIN_RUN_MINUTES, deadline.isoformat())
        return 2
    try:
        ref = deps.engine_ref()
    except UncleanCheckout as exc:
        logger.error("refusing to benchmark: %s", exc)
        return 2
    try:
        repost_pending(client, runs_dir, now)
    except (httpx.TransportError, AltAgiHTTPError) as exc:
        logger.error("alt-agi unreachable with pending results; not claiming: %s", exc)
        return 2
    wanted = list(phases) if phases is not None else claim_phases()
    if not wanted:
        logger.info("no claimable phases")
        return RC_IDLE
    catalog = build_catalog(engine_ref=ref)
    client.put_catalog(catalog)
    payload = client.claim(wanted)
    if payload is None:
        logger.info("nothing to claim for phases %s", wanted)
        return RC_IDLE
    exp_id, claim_id = claim_ids(payload)
    try:
        claim = parse_claim(payload)
        if claim.phase not in wanted:
            raise ClaimError(f"alt-agi handed out a {claim.phase} claim; this runner asked "
                             f"for {wanted}")
        logger.info("claimed %s phase=%s window=%s..%s overrides=%s%s", claim.experiment_id,
                    claim.phase, claim.start, claim.end, sorted(claim.overrides),
                    f" playbook={json.dumps(claim.playbook, sort_keys=True)}"
                    if claim.playbook else "")
        execute_claim(claim, runs_dir=runs_dir, deadline=deadline, deps=deps,
                      catalog_version=catalog["catalog_version"])
    except Exception as exc:  # noqa: BLE001 — every failure is reported to alt-agi
        logger.exception("experiment %s failed", exp_id)
        text = (exc.failure_text() if isinstance(exc, ReasonedFailure)
                else f"{type(exc).__name__}: {exc}")
        _report_failure(client, exp_id, claim_id, text)
        return 1
    try:
        post_persisted(client, result_path(runs_dir, claim, PENDING))
    except Exception as exc:  # noqa: BLE001 — classified below
        if is_transient(exc):
            logger.error("alt-agi unavailable; result for %s kept pending for re-post: %s",
                         claim.experiment_id, exc)
            return 1
        # definitive 4xx (file already renamed .rejected) or a local error → runner-failure
        logger.exception("result for %s rejected", claim.experiment_id)
        _report_failure(client, exp_id, claim_id, f"result rejected: {exc}")
        return 1
    logger.info("posted result for %s", claim.experiment_id)
    return 0


def _report_failure(client: AltAgiClient, exp_id: str | None, claim_id: str | None,
                    error: str) -> None:
    if not (exp_id and claim_id):
        logger.error("claim without experiment_id/claim_id; cannot post runner-failure")
        return
    try:
        client.post_failure(exp_id, claim_id, error)
    except Exception:  # noqa: BLE001
        logger.exception("could not post runner-failure for %s", exp_id)
