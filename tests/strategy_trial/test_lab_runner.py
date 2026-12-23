"""Host-side lab runner: pinned checkout, host static gates, a locked-down sandbox command."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from backtest.strategy_sim import lab_runner as lr

SHA = "a" * 40


def _cfg(tmp_path: Path) -> lr.Config:
    (tmp_path / "alt-data" / "trials" / "T-x").mkdir(parents=True)
    (tmp_path / "alt-data" / "trials" / "T-x" / "trial.yaml").write_text(
        "arms:\n- name: A\n  change: x\n  results:\n    dev:\n      sharpe_ann: 0.3\n")
    return lr.Config(repo=tmp_path / "repo", data_base=tmp_path / "base",
                     data_swing=tmp_path / "swing", alt_data=tmp_path / "alt-data",
                     state_dir=tmp_path / "state")


class FakeRun:
    """Records commands; plays git and podman."""

    def __init__(self, files: str, strategy_src: str = "from app.strategy_sdk import CASH\n",
                 result: dict[str, Any] | None = None) -> None:
        self.files, self.src, self.result = files, strategy_src, result
        self.cmds: list[list[str]] = []

    def __call__(self, cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.cmds.append(cmd)
        out = ""
        if cmd[:1] == ["git"] and "worktree" in cmd and "add" in cmd:
            dest = Path(cmd[cmd.index("--detach") + 1])
            pkg = dest / "app" / "strategies" / "qqq_trend"
            pkg.mkdir(parents=True)
            (pkg / "strategy.py").write_text(self.src)
        elif "rev-parse" in cmd:
            out = SHA
        elif "diff" in cmd:
            out = self.files
        elif cmd[:2] == ["podman", "run"] and self.result is not None:
            mount = next(a for a in cmd if a.endswith(":/out:rw"))
            Path(mount.split(":")[0], "result.json").write_text(json.dumps(self.result))
        return subprocess.CompletedProcess(cmd, 0, out, "")


CLAIM = {"trial_id": "LT-1", "lease_id": "L", "commit": SHA, "package": "qqq_trend",
         "step": "development", "template": "beat-cash-v1", "pass_overrides": {}}


def test_runs_a_clean_candidate_in_a_locked_down_container(tmp_path: Path) -> None:
    run = FakeRun("app/strategies/qqq_trend/strategy.py\n",
                  result={"status": "completed", "result": {"pass": False}})
    doc = lr.run_trial(_cfg(tmp_path), CLAIM, run)
    assert doc["status"] == "completed" and doc["commit"] == SHA
    podman = next(c for c in run.cmds if c[:2] == ["podman", "run"])
    for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "no-new-privileges",
                 "--pids-limit"):
        assert flag in podman
    assert all(m.endswith(":ro") for m in podman if m.endswith((":/work:ro", ":/data/base:ro")))
    assert not any("TOKEN" in a or "ALPACA" in a for a in podman)   # no secrets in the sandbox
    job = json.loads(next(Path(tmp_path).rglob("development.json")).read_text())
    assert job["trial_id"] == "LT-1"
    assert any("remove" in c for c in run.cmds)                     # worktree cleaned up


def test_job_carries_the_global_trial_count(tmp_path: Path) -> None:
    job = lr.build_job(_cfg(tmp_path), CLAIM)
    assert job["global_trials"] == {"n_trials": 2, "sharpe_values": [0.3]}


@pytest.mark.parametrize(("files", "src", "needle"), [
    ("app/strategies/qqq_trend/strategy.py\napp/strategies/registry.py\n", None, "path gate"),
    ("app/strategies/other/strategy.py\n", None, "path gate"),
    ("app/strategies/qqq_trend/strategy.py\n", "import socket\n", "purity"),
])
def test_host_gates_refuse_before_the_sandbox(tmp_path: Path, files: str, src: str | None,
                                              needle: str) -> None:
    run = FakeRun(files, **({"strategy_src": src} if src else {}))
    with pytest.raises(lr.RunnerRefused, match=needle):
        lr.run_trial(_cfg(tmp_path), CLAIM, run)
    assert not any(c[:2] == ["podman", "run"] for c in run.cmds)
    assert any("remove" in c for c in run.cmds)


def test_only_full_shas_are_checked_out(tmp_path: Path) -> None:
    with pytest.raises(lr.RunnerRefused, match="40-hex"):
        lr.run_trial(_cfg(tmp_path), {**CLAIM, "commit": "main"}, FakeRun(""))


def test_holdout_uses_this_hosts_development_record_only(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    with pytest.raises(lr.RunnerRefused, match="no development result"):
        lr.build_job(cfg, {**CLAIM, "step": "holdout",
                           "development_result": {"pass": True}})   # claim's copy is ignored
    (cfg.state_dir / "LT-1").mkdir(parents=True)
    (cfg.state_dir / "LT-1" / "development.json").write_text(json.dumps({"result": {"x": 1}}))
    assert lr.build_job(cfg, {**CLAIM, "step": "holdout"})["development_result"] == {"x": 1}


def test_once_claims_runs_and_posts(tmp_path: Path) -> None:
    posted: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer t"
        if req.url.path.endswith("/claim"):
            return httpx.Response(200, json={**CLAIM, "commit": "bad"})
        posted.append(json.loads(req.content))
        return httpx.Response(200, json={})

    client = lr.LabClient("http://agi", "t", transport=httpx.MockTransport(handler))
    doc = lr.once(_cfg(tmp_path), client, FakeRun(""))
    assert doc is not None and doc["status"] == "refused"
    assert posted[0]["lease_id"] == "L" and posted[0]["result"]["status"] == "refused"


def test_no_claim_is_a_no_op(tmp_path: Path) -> None:
    client = lr.LabClient("http://agi", "t",
                          transport=httpx.MockTransport(lambda r: httpx.Response(204)))
    assert lr.once(_cfg(tmp_path), client, FakeRun("")) is None
