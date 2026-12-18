"""Replications: run the primary's engine from a pinned worktree."""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from backtest.experiment_runner.claims import Claim, phase_dir
from backtest.experiment_runner.common import (
    REPO_ROOT,
    STATE_DIR,
    DeadlineExceeded,
    _write_json,
    logger,
)
from backtest.experiment_runner.digests import _SHA40, _git

PINNED_MAX_AGE_DAYS = 30
ARM_REQUEST = "arm-request.json"
ARM_RESULT = "arm-result.json"


class PinError(Exception):
    """The replication's pinned engine cannot be used (missing, unknown, not on main)."""


@dataclass(frozen=True)
class Pin:
    engine_ref: str
    engine_digest: str | None
    baseline_digest: str | None


def claim_pin(claim: Claim) -> Pin:
    """The primary's engine pin from a replication claim: ``pinned`` (alt-agi v1.4
    claim) or ``experiment.evaluation_plan.primary_engine_*`` as a fallback."""
    raw = claim.raw

    def obj(v: Any) -> dict[str, Any]:
        return v if isinstance(v, dict) else {}

    pinned = obj(raw.get("pinned"))
    plan = obj(obj(raw.get("experiment") or raw).get("evaluation_plan"))
    ref = pinned.get("engine_ref") or plan.get("primary_engine_ref")
    if not isinstance(ref, str) or not _SHA40.match(ref):
        raise PinError(f"replication claim has no clean pinned engine_ref ({ref!r})")
    return Pin(ref, pinned.get("engine_digest") or plan.get("primary_engine_digest"),
               pinned.get("baseline_digest") or plan.get("baseline_digest"))


def _is_ancestor_of_main(repo: Path, sha: str) -> bool:
    try:
        r = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", sha,
                            "refs/remotes/origin/main"], capture_output=True, text=True,
                           timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PinError(f"cannot check ancestry of {sha[:12]}: {exc}") from exc
    if r.returncode not in (0, 1):
        raise PinError(f"unknown engine_ref {sha[:12]}: {r.stderr.strip()[:200]}")
    return r.returncode == 0


def _tree_at(tree: Path, sha: str) -> bool:
    try:
        return (_git(tree, "rev-parse", "HEAD").strip() == sha
                and not _git(tree, "status", "--porcelain").strip())
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_pinned_worktree(sha: str, *, repo: Path = REPO_ROOT,
                           state_dir: Path | None = None) -> Path:
    """Create or reuse ``<state>/pinned/<sha>``: a clean detached worktree at ``sha``
    that is an ancestor of origin/main. Raises PinError otherwise."""
    if not _SHA40.match(sha):
        raise PinError(f"engine_ref {sha!r} is not a 40-hex sha")
    if not _is_ancestor_of_main(repo, sha):
        raise PinError(f"engine_ref {sha[:12]} is not an ancestor of origin/main")
    root = (state_dir or STATE_DIR) / "pinned"
    tree = root / sha
    try:
        if (tree / ".git").exists():
            if not _tree_at(tree, sha):
                _git(tree, "checkout", "--quiet", "--force", "--detach", sha)
                _git(tree, "clean", "-fdxq")
        else:
            root.mkdir(parents=True, exist_ok=True)
            _git(repo, "worktree", "prune")
            _git(repo, "worktree", "add", "--quiet", "--detach", str(tree), sha)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PinError(f"cannot prepare pinned worktree for {sha[:12]}: {exc}") from exc
    if not _tree_at(tree, sha):
        raise PinError(f"pinned worktree {tree} is not clean at {sha[:12]}")
    (root / f"{sha}.last-used").touch()
    return tree


def prune_pinned_worktrees(*, now: float | None = None, repo: Path = REPO_ROOT,
                           state_dir: Path | None = None, keep: frozenset[str] = frozenset(),
                           max_age_days: int = PINNED_MAX_AGE_DAYS) -> list[str]:
    """Remove pinned worktrees not used for ``max_age_days``. Returns removed shas."""
    root = (state_dir or STATE_DIR) / "pinned"
    if not root.is_dir():
        return []
    cutoff = (now if now is not None else time.time()) - max_age_days * 86400
    removed: list[str] = []
    for tree in sorted(root.iterdir()):
        sha = tree.name
        if not (tree.is_dir() and _SHA40.match(sha)) or sha in keep:
            continue
        marker = root / f"{sha}.last-used"
        last = (marker if marker.exists() else tree).stat().st_mtime
        if last >= cutoff:
            continue
        try:
            _git(repo, "worktree", "remove", "--force", str(tree))
        except (OSError, subprocess.SubprocessError):
            import shutil  # noqa: PLC0415
            shutil.rmtree(tree, ignore_errors=True)
            try:
                _git(repo, "worktree", "prune")
            except (OSError, subprocess.SubprocessError):
                pass
        marker.unlink(missing_ok=True)
        removed.append(sha)
        logger.info("pruned pinned worktree %s", sha[:12])
    return removed


def _claim_request(claim: Claim, runs_dir: Path, deadline: datetime, sha: str) -> dict[str, Any]:
    return {"experiment_id": claim.experiment_id, "claim_id": claim.claim_id,
            "phase": claim.phase, "start": claim.start.isoformat(),
            "end": claim.end.isoformat(), "in_sample_end": claim.in_sample_end.isoformat(),
            "oos_start": claim.oos_start.isoformat(), "overrides": claim.overrides,
            "catalog_version": claim.catalog_version, "deadline": deadline.isoformat(),
            "runs_dir": str(runs_dir.resolve()), "engine_ref": sha,
            "account_equity": (None if claim.account_equity is None
                               else str(claim.account_equity)),
            "equity_note": claim.equity_note,
            "baseline_overrides": claim.baseline_overrides,
            "playbook": claim.playbook}


def run_pinned_arms(claim: Claim, runs_dir: Path, deadline: datetime, *,
                    repo: Path = REPO_ROOT, state_dir: Path | None = None,
                    python: str | None = None) -> dict[str, Any]:
    """Run both arms with the primary's engine: ``python -m backtest.cli experiment-arm``
    inside ``<state>/pinned/<engine_ref>`` (that tree's code computes runs, metrics and
    engine_digest). This process only prepares the tree and reads the JSON result."""
    import sys  # noqa: PLC0415
    pin = claim_pin(claim)
    tree = ensure_pinned_worktree(pin.engine_ref, repo=repo, state_dir=state_dir)
    prune_pinned_worktrees(repo=repo, state_dir=state_dir, keep=frozenset({pin.engine_ref}))
    work = runs_dir / claim.experiment_id / phase_dir(claim)
    work.mkdir(parents=True, exist_ok=True)
    req, out = work / ARM_REQUEST, work / ARM_RESULT
    out.unlink(missing_ok=True)
    _write_json(req, _claim_request(claim, runs_dir, deadline, pin.engine_ref))
    from backtest.cache import DATA_ROOT  # noqa: PLC0415
    env = {**os.environ, "PYTHONPATH": str(tree), "BACKTEST_DATA_DIR": str(DATA_ROOT.resolve()),
           "BACKTEST_RUNS_DIR": str(runs_dir.resolve())}
    budget = _child_budget(deadline)
    cmd = [python or sys.executable, "-m", "backtest.cli", "experiment-arm",
           "--request", str(req.resolve()), "--out", str(out.resolve())]
    try:
        proc = subprocess.run(cmd, cwd=tree, env=env, timeout=budget, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DeadlineExceeded(f"pinned arm run exceeded {budget:.0f}s") from exc
    result: dict[str, Any] = json.loads(out.read_text()) if out.exists() else {}
    if proc.returncode != 0 or not result.get("ok"):
        raise RuntimeError(f"pinned engine {pin.engine_ref[:12]} arm run failed "
                           f"(rc={proc.returncode}): {str(result.get('error'))[:1500]}")
    notes = list(result.get("notes") or [])
    notes.append(f"replication ran the primary's engine {pin.engine_ref} (pinned worktree)")
    if pin.engine_digest and result.get("engine_digest") != pin.engine_digest:
        notes.append("engine_digest differs from the primary's although the code is pinned "
                     "(environment or data drift)")
    if pin.baseline_digest and result.get("baseline_digest") != pin.baseline_digest:
        notes.append("baseline_digest differs from the primary's")
    result["notes"] = notes
    return result


def _child_budget(deadline: datetime) -> float:
    return max(60.0, (deadline - datetime.now(deadline.tzinfo)).total_seconds() + 120)
