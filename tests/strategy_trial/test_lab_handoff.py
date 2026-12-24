"""Codegen handoff: approved spec → agent-strategy issue → gated PR commit registered with alt-agi."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from backtest.strategy_sim import lab_runner as lr
from backtest.strategy_sim.lab_handoff import GitHubCli, branch_for, handoff, issue_body

SPEC = {"schema": "altoguarda.strategy-spec.v1", "strategy_id": "spy-trend", "package": "spy_trend",
        "version": "1.0.0"}


def row(**over: Any) -> dict[str, Any]:
    base = {"spec_id": "spec_1", "idea_id": "idea_1", "digest": "d" * 16, "spec": SPEC,
            "idea_state": "APPROVED", "issue_url": None, "commit_sha": None}
    return {**base, **over}


class FakeApi:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.issues, self.builds = rows, [], []

    def specs(self) -> list[dict[str, Any]]:
        return self.rows

    def set_issue(self, spec_id: str, issue_url: str) -> None:
        self.issues.append((spec_id, issue_url))

    def set_build(self, spec_id: str, commit: str, pr_url: str) -> None:
        self.builds.append((spec_id, commit, pr_url))


class FakeGh:
    def __init__(self, prs: list[dict[str, Any]] | None = None, checks: list[dict[str, Any]] | None = None):
        self.calls: list[tuple[list[str], str | None]] = []
        self.prs, self.checks = prs or [], checks or []

    def __call__(self, argv: Sequence[str], stdin: str | None) -> str:
        self.calls.append((list(argv), stdin))
        if argv[:2] == ["issue", "create"]:
            return "https://github.com/rrbanda/alt-backend/issues/42\n"
        if argv[:2] == ["pr", "list"]:
            return json.dumps(self.prs)
        if argv[:2] == ["pr", "checks"]:
            return json.dumps(self.checks)
        raise AssertionError(argv)


def test_an_approved_spec_gets_an_issue_with_the_spec():
    api, gh = FakeApi([row()]), FakeGh()
    done = handoff(api, GitHubCli("rrbanda/alt-backend", run=gh))
    assert done == [{"spec_id": "spec_1", "action": "issue",
                     "url": "https://github.com/rrbanda/alt-backend/issues/42"}]
    argv, body = gh.calls[0]
    assert "--label" in argv and "agent-strategy" in argv and "-R" in argv
    assert body is not None and "```json" in body and json.loads(body.split("```json\n")[1].split("\n```")[0]) == SPEC
    assert api.issues == [("spec_1", "https://github.com/rrbanda/alt-backend/issues/42")]


def test_the_commit_is_registered_only_after_the_gate_passed():
    pr = {"number": 7, "url": "https://github.com/rrbanda/alt-backend/pull/7", "headRefOid": "a" * 40}
    issued = row(issue_url="https://github.com/rrbanda/alt-backend/issues/42")
    pending = FakeGh(prs=[pr], checks=[{"workflow": "Strategy PR gate", "state": "PENDING"}])
    api = FakeApi([issued])
    assert handoff(api, GitHubCli("r/x", run=pending))[0]["action"] == "waiting-for-gate" and not api.builds
    failed = FakeGh(prs=[pr], checks=[{"workflow": "Strategy PR gate", "state": "FAILURE"}])
    handoff(api, GitHubCli("r/x", run=failed))
    assert not api.builds
    unrelated = FakeGh(prs=[pr], checks=[{"workflow": "Migrated backend tests", "state": "SUCCESS"}])
    handoff(api, GitHubCli("r/x", run=unrelated))
    assert not api.builds                                       # the gate itself must have run and passed
    ok = FakeGh(prs=[pr], checks=[{"workflow": "Strategy PR gate", "state": "SUCCESS"}])
    handoff(api, GitHubCli("r/x", run=ok))
    assert api.builds == [("spec_1", "a" * 40, pr["url"])]
    assert ["pr", "list", "-R", "r/x", "--head", branch_for("spy_trend")] == ok.calls[0][0][:6]


def test_built_or_finished_specs_are_left_alone():
    api, gh = FakeApi([row(commit_sha="b" * 40), row(idea_state="FAILED")]), FakeGh()
    assert handoff(api, GitHubCli("r/x", run=gh)) == [] and gh.calls == []


def test_issue_body_names_the_branch_and_the_digest():
    body = issue_body(row())
    assert "agent/strategy-spy-trend" in body and "d" * 16 in body and "app/strategies/spy_trend/" in body


def test_holdout_reads_the_development_record_of_the_same_spec(tmp_path):
    cfg = lr.Config(repo=tmp_path, data_base=tmp_path, data_swing=tmp_path, alt_data=tmp_path,
                    state_dir=tmp_path / "state")
    (cfg.state_dir / "spec_1").mkdir(parents=True)
    (cfg.state_dir / "spec_1" / "development.json").write_text(json.dumps({"result": {"pass": True}}))
    job = lr.build_job(cfg, {"trial_id": "trial_hold", "spec_id": "spec_1", "step": "holdout",
                             "package": "p", "template": "beat-cash-v1"})
    assert job["development_result"] == {"pass": True}


def test_development_uses_the_larger_trial_count(tmp_path):
    (tmp_path / "trials").mkdir()
    cfg = lr.Config(repo=tmp_path, data_base=tmp_path, data_swing=tmp_path, alt_data=tmp_path,
                    state_dir=tmp_path / "state")
    job = lr.build_job(cfg, {"trial_id": "t", "spec_id": "s", "step": "development", "package": "p",
                             "template": "beat-cash-v1", "global_trials": {"n_trials": 57}})
    assert job["global_trials"]["n_trials"] == 57
