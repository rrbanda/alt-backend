"""Host-side Strategy Lab trial runner (ADR-010 §4): claim → pinned checkout → sandbox → post.

    python -m backtest.strategy_sim.lab_runner handoff     # issues for approved specs; gated PR commits
    python -m backtest.strategy_sim.lab_runner once        # claim and run at most one trial
    python -m backtest.strategy_sim.lab_runner local --commit <sha> --package <pkg> \\
        --step development                                  # no alt-agi: run and print

Per trial:

1. Claim from alt-agi (``POST /v1/lab/trials/claim``; the same claim/lease pattern as
   experiments). The claim names the alt-backend commit (the strategy PR's head), the package,
   the step, the pass template and any tightening overrides.
2. Check out that exact commit into a fresh detached worktree and verify ``HEAD``.
3. Static gates **on the host, without importing anything**: the commit may change only one
   package under ``app/strategies/<id>/`` (the PR gate's path rule) and that package passes
   the purity check.
4. Write ``job.json``. The global trial count comes from the host's alt-data checkout, and the
   holdout's development result from this host's own record of that trial, never from the claim.
5. Run ``scripts/strategy_sandbox.py`` in a container: ``--network=none``, read-only root, the
   checkout, data and job mounted read-only, no environment secrets, all capabilities dropped,
   CPU/memory/pids/time caps.
6. Post ``result.json`` to ``/v1/lab/trials/<id>/results`` and keep a copy on the host.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger("lab_runner")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class Config:
    repo: Path                     # alt-backend clone used for worktrees
    data_base: Path                # holdout_data (read-only mount)
    data_swing: Path               # swing_v4 (read-only mount)
    alt_data: Path                 # alt-data checkout (global trial count)
    state_dir: Path                # this host's trial records
    image: str = "localhost/alt-backend-sandbox:latest"
    remote: str = "origin"         # where PR commits are fetched from (a pinned mirror's GitHub remote)
    base: str = "origin/main"      # what the path gate diffs against (the latest alt-backend main)
    podman: str = "podman"
    memory: str = "6g"
    cpus: str = "2"
    timeout_s: float = 3600.0

    @classmethod
    def from_env(cls) -> Config:
        home = Path.home()
        env = os.environ.get
        return cls(
            repo=Path(env("LAB_RUNNER_REPO", str(home / "workspace/alt-backend"))),
            data_base=Path(env("SWING_BASE_DATA",
                               str(home / ".altoguarda/research/holdout_data"))),
            data_swing=Path(env("SWING_DATA_DIR", str(home / ".altoguarda/research/swing_v4"))),
            alt_data=Path(env("ALT_DATA_DIR", str(home / "workspace/alt-data"))),
            state_dir=Path(env("LAB_RUNNER_STATE", str(home / ".altoguarda/lab-trials"))),
            image=env("LAB_SANDBOX_IMAGE", "localhost/alt-backend-sandbox:latest"),
            remote=env("LAB_RUNNER_REMOTE", "origin"),
            base=env("LAB_RUNNER_BASE", "origin/main"),
        )


class RunnerRefused(RuntimeError):
    pass


def _default_run(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout,
                          check=False)


# ── 2/3. pinned checkout and host-side static gates ───────────────────────────

def checkout(cfg: Config, commit: str, dest: Path, run: Runner = _default_run) -> None:
    if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        raise RunnerRefused(f"commit must be a full 40-hex sha, got {commit!r}")
    git = ["git", "-C", str(cfg.repo)]
    run([*git, "fetch", "--quiet", cfg.remote, f"+refs/heads/main:refs/remotes/{cfg.remote}/main", commit], 300)
    r = run([*git, "worktree", "add", "--detach", str(dest), commit], 300)
    if r.returncode != 0:
        raise RunnerRefused(f"worktree add failed: {r.stderr.strip()[:300]}")
    head = run(["git", "-C", str(dest), "rev-parse", "HEAD"], 60).stdout.strip()
    if head != commit:
        raise RunnerRefused(f"checkout is at {head}, expected {commit}")


def remove_checkout(cfg: Config, dest: Path, run: Runner = _default_run) -> None:
    run(["git", "-C", str(cfg.repo), "worktree", "remove", "--force", str(dest)], 120)


def static_gates(cfg: Config, worktree: Path, package: str, base: str = "origin/main",
                 run: Runner = _default_run) -> None:
    """Path rule and purity, by reading files only (nothing from the candidate is imported)."""
    from backtest.strategy_sim.conformance import check_purity, strategy_package

    diff = run(["git", "-C", str(worktree), "diff", "--name-only", f"{base}...HEAD"], 120)
    files = [f for f in diff.stdout.splitlines() if f.strip()]
    found, problems = strategy_package(files)
    if found != package:
        raise RunnerRefused(f"path gate: {problems or [f'package {found!r} != {package!r}']}")
    purity = check_purity(worktree / "app" / "strategies" / package, f"app.strategies.{package}")
    if not purity.passed:
        raise RunnerRefused(f"purity: {purity.detail}")


# ── 4/5. job and sandbox ──────────────────────────────────────────────────────

def build_job(cfg: Config, claim: dict[str, Any]) -> dict[str, Any]:
    from backtest.strategy_sim.trial import global_trials

    job: dict[str, Any] = {k: claim.get(k) for k in
                           ("trial_id", "package", "step", "template", "pass_overrides")}
    job["job_id"] = claim["trial_id"]
    if claim["step"] == "development":
        g = global_trials(cfg.alt_data)
        # alt-agi's count adds the specs approved since the catalog was published (pre-registered,
        # not yet recorded in alt-data); never use fewer trials than either source knows
        claimed = int((claim.get("global_trials") or {}).get("n_trials") or 0)
        job["global_trials"] = {"n_trials": max(g.n_trials, claimed),
                                "sharpe_values": list(g.sharpe_values)}
    else:
        own = _record_dir(cfg, claim) / "development.json"
        if not own.exists():
            raise RunnerRefused("holdout refused: this host has no development result")
        job["development_result"] = json.loads(own.read_text()).get("result")
    return job


def sandbox_command(cfg: Config, worktree: Path, job_dir: Path, out_dir: Path) -> list[str]:
    return [
        cfg.podman, "run", "--rm", "--network=none", "--read-only", "--tmpfs", "/tmp:size=256m",
        "--cap-drop=ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534",
        "--memory", cfg.memory, "--cpus", cfg.cpus, "--pids-limit", "256",
        "--env", "SWING_BASE_DATA=/data/base", "--env", "SWING_DATA_DIR=/data/swing",
        "--env", "PYTHONDONTWRITEBYTECODE=1",
        "-v", f"{worktree}:/work:ro", "-v", f"{cfg.data_base}:/data/base:ro",
        "-v", f"{cfg.data_swing}:/data/swing:ro", "-v", f"{job_dir}:/job:ro",
        "-v", f"{out_dir}:/out:rw", "--workdir", "/work", cfg.image,
        "python", "-IB", "/work/scripts/strategy_sandbox.py", "--job", "/job/job.json",
        "--out", "/out",
    ]


def _safe(trial_id: str) -> str:
    return quote(str(trial_id), safe="-_.")


def _record_dir(cfg: Config, claim: dict[str, Any]) -> Path:
    """This host's record of one spec's trial steps (development and holdout share it)."""
    return cfg.state_dir / _safe(str(claim.get("spec_id") or claim["trial_id"]))


def run_trial(cfg: Config, claim: dict[str, Any], run: Runner = _default_run,
              base: str | None = None) -> dict[str, Any]:
    """Steps 2–5 for one claim; returns the result document (also kept under state_dir)."""
    package = str(claim.get("package") or "")
    with tempfile.TemporaryDirectory(prefix="lab-trial-") as tmp:
        tmpdir = Path(tmp)
        worktree, job_dir, out_dir = tmpdir / "work", tmpdir / "job", tmpdir / "out"
        job_dir.mkdir()
        out_dir.mkdir()
        out_dir.chmod(0o777)                       # the container runs as nobody
        checkout(cfg, str(claim.get("commit", "")), worktree, run)
        try:
            static_gates(cfg, worktree, package, base=base or cfg.base, run=run)
            (job_dir / "job.json").write_text(json.dumps(build_job(cfg, claim)))
            proc = run(sandbox_command(cfg, worktree, job_dir, out_dir), cfg.timeout_s)
            result_file = out_dir / "result.json"
            if not result_file.exists():
                doc: dict[str, Any] = {"status": "error",
                                       "reason": f"sandbox exited {proc.returncode} without "
                                                 f"a result: {proc.stderr.strip()[-500:]}"}
            else:
                doc = json.loads(result_file.read_text())
        finally:
            remove_checkout(cfg, worktree, run)
    doc.update({"trial_id": claim["trial_id"], "commit": claim.get("commit"),
                "package": package, "step": claim.get("step")})
    record = _record_dir(cfg, claim)
    record.mkdir(parents=True, exist_ok=True)
    (record / f"{claim['step']}.json").write_text(json.dumps(doc, indent=1, default=str))
    return doc


# ── 1/6. alt-agi ──────────────────────────────────────────────────────────────

class LabClient:
    """``/v1/lab/trials`` claim/results. The token lives only in the Authorization header."""

    def __init__(self, base_url: str, token: str,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not token:
            raise ValueError("missing alt-agi token")
        self._http = httpx.Client(base_url=base_url.rstrip("/"), timeout=30.0,
                                  transport=transport,
                                  headers={"Authorization": f"Bearer {token}"})

    def claim(self) -> dict[str, Any] | None:
        r = self._http.post("/v1/lab/trials/claim", json={})
        if r.status_code == 204:
            return None
        r.raise_for_status()
        body: dict[str, Any] = r.json()
        return body

    def specs(self) -> list[dict[str, Any]]:
        r = self._http.get("/v1/lab/specs")
        r.raise_for_status()
        out: list[dict[str, Any]] = r.json().get("specs") or []
        return out

    def set_issue(self, spec_id: str, issue_url: str) -> None:
        self._http.post(f"/v1/lab/specs/{_safe(spec_id)}/issue",
                        json={"issue_url": issue_url}).raise_for_status()

    def set_build(self, spec_id: str, commit: str, pr_url: str) -> None:
        self._http.post(f"/v1/lab/specs/{_safe(spec_id)}/build",
                        json={"commit": commit, "pr_url": pr_url}).raise_for_status()

    def post_result(self, trial_id: str, lease_id: str, doc: dict[str, Any]) -> None:
        r = self._http.post(f"/v1/lab/trials/{_safe(trial_id)}/results",
                            json={"lease_id": lease_id, "result": doc})
        r.raise_for_status()


def once(cfg: Config, client: LabClient, run: Runner = _default_run) -> dict[str, Any] | None:
    claim = client.claim()
    if claim is None:
        return None
    try:
        doc = run_trial(cfg, claim, run)
    except RunnerRefused as exc:
        doc = {"trial_id": claim["trial_id"], "status": "refused", "reason": str(exc)}
    client.post_result(claim["trial_id"], str(claim.get("lease_id", "")), doc)
    logger.info("trial %s: %s", claim["trial_id"], doc.get("status"))
    return doc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("once")
    sub.add_parser("handoff", help="file agent-strategy issues and register gated PR commits")
    loc = sub.add_parser("local")
    loc.add_argument("--commit", required=True)
    loc.add_argument("--package", required=True)
    loc.add_argument("--step", choices=["development", "holdout"], default="development")
    loc.add_argument("--template", default="beat-cash-v1")
    loc.add_argument("--trial-id", default=None)
    loc.add_argument("--base", default=None, help="what the path gate diffs against (default LAB_RUNNER_BASE)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    cfg = Config.from_env()
    if args.cmd != "handoff" and shutil.which(cfg.podman) is None:
        logger.error("%s not found", cfg.podman)
        return 1
    if args.cmd == "local":
        claim = {"trial_id": args.trial_id or f"local-{args.package}-{args.commit[:8]}",
                 "commit": args.commit, "package": args.package, "step": args.step,
                 "template": args.template, "pass_overrides": {}}
        doc = run_trial(cfg, claim, base=args.base)
        print(json.dumps({k: doc.get(k) for k in ("trial_id", "status", "reason")}, indent=1))
        print(json.dumps((doc.get("result") or {}).get("checks"), indent=1))
        return 0
    client = LabClient(os.environ.get("ALT_AGI_API_URL", "http://localhost:8090"),
                       os.environ.get("ALT_AGI_EXPERIMENT_RUNNER_TOKEN", ""))
    if args.cmd == "handoff":
        from backtest.strategy_sim.lab_handoff import GitHubCli, handoff

        repo = os.environ.get("LAB_STRATEGY_REPO", "rrbanda/alt-backend")
        print(json.dumps(handoff(client, GitHubCli(repo))))
        return 0
    once(cfg, client)
    return 0


if __name__ == "__main__":
    sys.exit(main())
