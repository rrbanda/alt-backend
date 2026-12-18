"""Forward confirmation (contract v1.7): new bars, current engine, old vs promoted values."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from backtest.experiment_runner.claims import Claim, phase_dir
from backtest.experiment_runner.common import (
    REPO_ROOT,
    DeadlineExceeded,
    ReasonedFailure,
    _write_json,
)
from backtest.experiment_runner.digests import pinned_engine_ref
from backtest.experiment_runner.pinned import (
    ARM_REQUEST,
    ARM_RESULT,
    _child_budget,
    _claim_request,
)

if TYPE_CHECKING:
    from backtest.experiment_runner.runner import RunnerDeps


class ForwardDataUnavailable(ReasonedFailure):
    """The forward bar cache could not be prepared (download failed / incomplete)."""
    reason = "forward_data_unavailable"


FORWARD_CREDENTIAL_ENVS = ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY")


def _default_forward_dir() -> Path:
    from backtest.forward_data import default_forward_dir  # noqa: PLC0415
    return default_forward_dir()


def forward_capable() -> bool:
    """True when this runner can download forward bars (market-data credentials set). A
    runner that cannot must not list "forward" in its claim (it would burn attempts)."""
    return all(os.environ.get(k, "").strip() for k in FORWARD_CREDENTIAL_ENVS)


def _research_root() -> Path:
    from backtest.cache import DATA_ROOT  # noqa: PLC0415
    return DATA_ROOT


def _forward_part(claim: Claim, runs_dir: Path, deadline: datetime,
                  deps: RunnerDeps) -> dict[str, Any]:
    from backtest.forward_data import ForwardDataError, ensure_separate  # noqa: PLC0415
    fdir = deps.forward_data_dir()
    try:
        ensure_separate(fdir, _research_root())
        info = deps.forward_download(claim, fdir, deadline)
    except ForwardDataError as exc:
        raise ForwardDataUnavailable(str(exc), window_end=claim.end.isoformat()) from exc
    if not info.get("ok"):
        raise ForwardDataUnavailable(str(info.get("error") or "forward download failed"),
                                     window_end=claim.end.isoformat())
    part = deps.forward_arms(claim, runs_dir, deadline, fdir)
    notes = list(part.get("notes") or [])
    notes.append(f"forward window {claim.start}..{claim.end}: bars from FORWARD_DATA_DIR "
                 f"(data digest {str(info.get('data_digest'))[:16]}), never backtest_data/; "
                 "current engine (clean origin/main)")
    notes.append("forward universe: asset list seeded from the research cache (symbols "
                 "listed since are absent); candidates built by the same point-in-time code")
    part["notes"] = notes
    return part


def run_forward_download(claim: Claim, fdir: Path, deadline: datetime, *,
                         python: str | None = None) -> dict[str, Any]:
    """``python -m backtest.cli forward-download`` with BACKTEST_DATA_DIR = the forward
    root (the downloader binds its paths at import, so it must be a fresh process)."""
    import sys  # noqa: PLC0415
    work = fdir / ".runs"
    work.mkdir(parents=True, exist_ok=True)
    out = work / f"download-{claim.experiment_id}-{claim.end.isoformat()}.json"
    out.unlink(missing_ok=True)
    env = {**os.environ, "BACKTEST_DATA_DIR": str(fdir.resolve()),
           "FORWARD_RESEARCH_DATA_DIR": str(_research_root().resolve())}
    cmd = [python or sys.executable, "-m", "backtest.cli", "forward-download",
           "--start", claim.start.isoformat(), "--end", claim.end.isoformat(),
           "--out", str(out)]
    try:
        proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, timeout=_child_budget(deadline),
                              check=False)
    except subprocess.TimeoutExpired as exc:
        raise DeadlineExceeded("forward download exceeded the deadline") from exc
    result: dict[str, Any] = json.loads(out.read_text()) if out.exists() else {}
    if proc.returncode != 0 or not result.get("ok"):
        return {"ok": False, "error": str(result.get("error") or f"rc={proc.returncode}")[:1500]}
    return result


def run_forward_arms(claim: Claim, runs_dir: Path, deadline: datetime, fdir: Path, *,
                     python: str | None = None) -> dict[str, Any]:
    """Both arms with the CURRENT engine (this clean origin/main checkout) over the
    forward cache: ``python -m backtest.cli experiment-arm`` in REPO_ROOT with
    BACKTEST_DATA_DIR = the forward root (engine_digest then covers the forward data)."""
    import sys  # noqa: PLC0415
    sha = pinned_engine_ref()
    work = runs_dir / claim.experiment_id / phase_dir(claim)
    work.mkdir(parents=True, exist_ok=True)
    req, out = work / ARM_REQUEST, work / ARM_RESULT
    out.unlink(missing_ok=True)
    _write_json(req, _claim_request(claim, runs_dir, deadline, sha))
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "BACKTEST_DATA_DIR": str(fdir.resolve()),
           "BACKTEST_RUNS_DIR": str(runs_dir.resolve())}
    cmd = [python or sys.executable, "-m", "backtest.cli", "experiment-arm",
           "--request", str(req.resolve()), "--out", str(out.resolve())]
    try:
        proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, timeout=_child_budget(deadline),
                              check=False)
    except subprocess.TimeoutExpired as exc:
        raise DeadlineExceeded("forward arm run exceeded the deadline") from exc
    result: dict[str, Any] = json.loads(out.read_text()) if out.exists() else {}
    if proc.returncode != 0 or not result.get("ok"):
        raise RuntimeError(f"forward arm run failed (rc={proc.returncode}): "
                           f"{str(result.get('error'))[:1500]}")
    return result
