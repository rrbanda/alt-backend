"""levers-guard: switch-off PR for an active alt-agi lever measured HURTS (fake gh/git/alt-agi)."""
from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from backtest import experiment_runner as er
from backtest.experiment_catalog import PromotionError
from backtest.experiment_promoter import Promoter
from backtest.lever_guard import (
    CONFIGMAP,
    GENERATED,
    GUARD_MARKER,
    LeverGuard,
    disabled_in,
    guard_branch_for,
    plan_disable_edits,
)

PR_URL = "https://github.com/rrbanda/alt-infra/pull/901"

# The guard edits the deploy repo (rrbanda/alt-infra). These tests run against a minimal
# stand-in with the same layout: the paper configmap, a generator, its generated output.
_FIXTURE_CONFIGMAP = """apiVersion: v1
kind: ConfigMap
metadata:
  name: altoguarda-paper-config
data:
  ALT_AGI_LEVERS_ENABLED: "true"
  ALT_AGI_LEVERS_DISABLED: "doubtful_sizing"
  OTHER_SETTING: "x"
"""
_FIXTURE_GEN = """import yaml


def generate(read):
    cm = yaml.safe_load(read("kube/configmap.yaml"))
    return yaml.safe_dump_all([cm], sort_keys=True)
"""


def _make_fixture_repo() -> Path:
    import tempfile

    root = Path(tempfile.mkdtemp(prefix="lever-guard-infra-"))
    (root / "kube" / "k8s" / "base").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / CONFIGMAP).write_text(_FIXTURE_CONFIGMAP)
    (root / "scripts" / "gen_k8s.py").write_text(_FIXTURE_GEN)
    (root / GENERATED).write_text(yaml.safe_dump_all([yaml.safe_load(_FIXTURE_CONFIGMAP)]))
    return root


REPO = _make_fixture_repo()
FILES = (CONFIGMAP, GENERATED, "scripts/gen_k8s.py")


def _lever(lid: str, verdict: str = "HURTS", mode: str = "active", source: str = "alt-agi") -> dict:
    return {"lever_id": lid, "source": source, "kind": "size", "order": 3, "bound": "b",
            "description": "d", "observed_mode": mode, "last_seen_session": "2030-03-01",
            "n_trades": 40, "n_applied_trades": 22, "shares_removed": 300, "total_effect": -412.5,
            "value": {"verdict": verdict, "reason": "r", "evaluable_sessions": 24, "applied_trades": 22,
                      "sessions_helped": 3, "sessions_hurt": 19,
                      "significance": {"mean": -17.2, "ci_low": -25.1, "ci_high": -8.4,
                                       "confidence": 0.95}}}


def _report(*levers: dict) -> dict:
    return {"method_version": "lever-value-v1", "environment": "paper",
            "window": {"first_session": "2030-01-02", "last_session": "2030-03-01"},
            "levers": list(levers)}


class FakeAgi:
    def __init__(self, report: dict):
        self.report = report
        self.calls: list[tuple[str, str]] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.method, str(req.url)))
        if req.url.path == "/v1/analytics/levers":
            return httpx.Response(200, json=self.report)
        if req.url.path == "/v1/ops/alerts/worker":
            self.alerts = [*getattr(self, "alerts", []), json.loads(req.content)]
            return httpx.Response(200, json={"created": True})
        return httpx.Response(404, json={})

    def client(self) -> er.AltAgiClient:
        return er.AltAgiClient("http://agi", "tok", transport=httpx.MockTransport(self.handler))


class FakeShell:
    def __init__(self, existing: list[dict[str, Any]] | None = None):
        self.cmds: list[list[str]] = []
        self.existing = existing or []
        self.worktree: Path | None = None
        self.pushed: dict[str, str] = {}

    def __call__(self, cmd: Sequence[str], cwd: Path | None = None) -> str:
        c = list(cmd)
        self.cmds.append(c)
        if c[:3] == ["gh", "pr", "list"]:
            return json.dumps(self.existing)
        if c[:3] == ["gh", "pr", "create"]:
            self.pushed["__body__"] = Path(c[c.index("--body-file") + 1]).read_text()
            return PR_URL + "\n"
        if "worktree" in c and "add" in c:
            wt = Path(c[-2])
            self.worktree = wt
            for rel in FILES:
                (wt / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(REPO / rel, wt / rel)
        if "commit" in c and self.worktree is not None:
            for rel in (CONFIGMAP, GENERATED):
                self.pushed[rel] = (self.worktree / rel).read_text()
        return ""


def _guard(report: dict, sh: FakeShell) -> tuple[LeverGuard, FakeAgi]:
    agi = FakeAgi(report)
    return LeverGuard(promoter=Promoter(client=agi.client(), run=sh, repo_dir=REPO)), agi


def test_hurts_active_lever_opens_switch_off_pr() -> None:
    sh = FakeShell()
    g, agi = _guard(_report(_lever("regime_sizing"), _lever("model_haircut", "HELPS")), sh)
    assert g.run() == 0
    assert agi.calls[0] == ("GET", "http://agi/v1/analytics/levers?environment=paper")
    flat = [" ".join(c) for c in sh.cmds]
    assert any("worktree add -B lever-guard/regime_sizing" in c for c in flat)
    assert any("push --force-with-lease=lever-guard/regime_sizing: -u origin lever-guard/regime_sizing"
               in c for c in flat)
    assert not any(c[:3] == ["gh", "pr", "merge"] or c[:2] == ["git", "merge"] for c in sh.cmds)
    assert sum(1 for c in sh.cmds if c[:3] == ["gh", "pr", "create"]) == 1
    cm = sh.pushed[CONFIGMAP]
    before = disabled_in((REPO / CONFIGMAP).read_text())
    assert disabled_in(cm) == sorted({*before, "regime_sizing"})
    # only that one line changed
    orig = (REPO / CONFIGMAP).read_text().splitlines()
    changed = [a for a, b in zip(orig, cm.splitlines(), strict=True) if a != b]
    assert len(changed) == 1 and changed[0].strip().startswith("ALT_AGI_LEVERS_DISABLED:")
    gen = [d for d in yaml.safe_load_all(sh.pushed[GENERATED]) if d]
    paper_cm = next(d for d in gen if d.get("kind") == "ConfigMap"
                    and "ALT_AGI_LEVERS_DISABLED" in (d.get("data") or {}))
    assert paper_cm["data"]["ALT_AGI_LEVERS_DISABLED"] == ",".join(sorted({*before, "regime_sizing"}))
    body = sh.pushed["__body__"]
    assert f"<!-- {GUARD_MARKER}: regime_sizing -->" in body
    assert "HURTS" in body and "[-25.1, -8.4]" in body and "2030-01-02" in body
    assert "Never merged automatically" in body
    assert any("regime_sizing: opened" in a for a in g.actions)
    assert not getattr(agi, "alerts", [])        # no ops alert call (not permitted)


@pytest.mark.parametrize("lever", [
    _lever("regime_sizing", verdict="COLLECTING"),
    _lever("regime_sizing", verdict="NO_DETECTABLE_EFFECT"),
    _lever("regime_sizing", mode="off"),
    _lever("market_regime_rule", source="rule"),
    _lever("risk_budget_cap", source="rule"),
    _lever("not_a_worker_lever"),
])
def test_never_acts_on_non_candidates(lever: dict) -> None:
    sh = FakeShell()
    g, _ = _guard(_report(lever), sh)
    assert g.run() == 0
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)
    assert not any("worktree" in c for c in sh.cmds)


@pytest.mark.parametrize("state", ["OPEN", "MERGED", "CLOSED"])
def test_existing_guard_pr_is_respected(state: str) -> None:
    existing = [{"url": PR_URL, "state": state,
                 "body": f"<!-- {GUARD_MARKER}: regime_sizing -->\nx"}]
    sh = FakeShell(existing=existing)
    g, _ = _guard(_report(_lever("regime_sizing")), sh)
    assert g.run() == 0
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)
    assert any(state.lower() in a for a in g.actions)


def test_pr_without_exact_marker_is_ignored() -> None:
    existing = [{"url": PR_URL, "state": "OPEN", "body": f"<!-- {GUARD_MARKER}: regime_sizing_x -->"}]
    sh = FakeShell(existing=existing)
    g, _ = _guard(_report(_lever("regime_sizing")), sh)
    assert g.run() == 0
    assert sum(1 for c in sh.cmds if c[:3] == ["gh", "pr", "create"]) == 1


def test_plan_edit_sorted_dedup_and_refuses_already_disabled() -> None:
    import re as _re

    def read(p: str) -> str:
        if p == CONFIGMAP:
            return _re.sub(r'ALT_AGI_LEVERS_DISABLED: "[^"]*"', 'ALT_AGI_LEVERS_DISABLED: "regime_sizing"',
                           (REPO / CONFIGMAP).read_text())
        return (REPO / p).read_text()

    edits = plan_disable_edits("model_haircut", read, lambda r: "GEN")
    assert disabled_in(edits[CONFIGMAP]) == ["model_haircut", "regime_sizing"]
    assert edits[GENERATED] == "GEN"
    with pytest.raises(PromotionError):
        plan_disable_edits("regime_sizing", read, lambda r: "GEN")


def test_branch_names_are_validated() -> None:
    assert guard_branch_for("doubtful_sizing") == "lever-guard/doubtful_sizing"
    for bad in ("../x", "A", "x y", ""):
        with pytest.raises(PromotionError):
            guard_branch_for(bad)


def test_malformed_registry_response_fails() -> None:
    agi = FakeAgi({"levers": "nope"})
    g = LeverGuard(promoter=Promoter(client=agi.client(), run=FakeShell(), repo_dir=REPO))
    with pytest.raises(er.AltAgiHTTPError):
        g.run()


def test_never_proposes_switching_off_a_skip_lever() -> None:
    sh = FakeShell()
    skip = {**_lever("catalyst_veto"), "kind": "skip"}
    g, _ = _guard(_report(skip), sh)
    assert g.run() == 0
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)
