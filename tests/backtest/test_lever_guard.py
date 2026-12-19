"""levers-guard: an issue on the deploy repo asks to switch off an active alt-agi lever measured
HURTS (fake gh / alt-agi). The guard never edits or checks out the deploy repo."""
from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from backtest import experiment_runner as er
from backtest.experiment_catalog import PromotionError
from backtest.experiment_promoter import Promoter
from backtest.lever_guard import GUARD_MARKER, LeverGuard, render_guard_body, validate_lever_id

ISSUE_URL = "https://github.com/rrbanda/alt-infra/issues/77"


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
        return httpx.Response(404, json={})

    def client(self) -> er.AltAgiClient:
        return er.AltAgiClient("http://agi", "tok", transport=httpx.MockTransport(self.handler))


class FakeShell:
    """Records commands; answers `gh issue list` with `existing` and `gh issue create` with a URL."""

    def __init__(self, existing: list[dict[str, Any]] | None = None):
        self.cmds: list[list[str]] = []
        self.existing = existing or []
        self.created_body: str | None = None

    def __call__(self, cmd: Sequence[str], cwd: Path | None = None) -> str:
        c = list(cmd)
        self.cmds.append(c)
        if c[:3] == ["gh", "issue", "list"]:
            return json.dumps(self.existing)
        if c[:3] == ["gh", "issue", "create"]:
            self.created_body = c[c.index("--body") + 1]
            return ISSUE_URL + "\n"
        raise AssertionError(f"unexpected command {c}")


def _guard(report: dict, sh: FakeShell) -> tuple[LeverGuard, FakeAgi]:
    agi = FakeAgi(report)
    promoter = Promoter(client=agi.client(), run=sh, github_repo="rrbanda/alt-infra")
    return LeverGuard(promoter=promoter), agi


def test_hurts_active_lever_opens_one_issue_on_the_deploy_repo() -> None:
    sh = FakeShell()
    g, agi = _guard(_report(_lever("regime_sizing"), _lever("model_haircut", "HELPS")), sh)
    assert g.run() == 0
    assert agi.calls[0] == ("GET", "http://agi/v1/analytics/levers?environment=paper")
    creates = [c for c in sh.cmds if c[:3] == ["gh", "issue", "create"]]
    assert len(creates) == 1 and creates[0][creates[0].index("--repo") + 1] == "rrbanda/alt-infra"
    assert "switch off regime_sizing" in creates[0][creates[0].index("--title") + 1]
    body = sh.created_body or ""
    assert f"<!-- {GUARD_MARKER}: regime_sizing -->" in body
    assert "HURTS" in body and "[-25.1, -8.4]" in body and "2030-01-02" in body
    assert "ALT_AGI_LEVERS_DISABLED" in body and "never edits" in body
    # never touches the deploy repo's files or git
    assert not any(c[0] == "git" for c in sh.cmds)
    assert not any("pr" in c[:3] for c in sh.cmds)
    assert any("regime_sizing: opened" in a for a in g.actions)


@pytest.mark.parametrize("lever", [
    _lever("regime_sizing", verdict="COLLECTING"),
    _lever("regime_sizing", verdict="NO_DETECTABLE_EFFECT"),
    _lever("regime_sizing", mode="off"),          # already switched off: no longer active
    _lever("market_regime_rule", source="rule"),
    _lever("not_a_worker_lever"),
    {**_lever("catalyst_veto"), "kind": "skip"},  # switching off a skip lever would ADD trades
])
def test_never_acts_on_non_candidates(lever: dict) -> None:
    sh = FakeShell()
    g, _ = _guard(_report(lever), sh)
    assert g.run() == 0
    assert sh.cmds == []


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_existing_issue_is_respected(state: str) -> None:
    sh = FakeShell(existing=[{"number": 7, "url": ISSUE_URL, "state": state,
                              "body": f"<!-- {GUARD_MARKER}: regime_sizing -->\nx"}])
    g, _ = _guard(_report(_lever("regime_sizing")), sh)
    assert g.run() == 0
    assert not any(c[:3] == ["gh", "issue", "create"] for c in sh.cmds)
    assert any(state.lower() in a for a in g.actions)


def test_issue_without_the_exact_marker_is_ignored() -> None:
    sh = FakeShell(existing=[{"number": 8, "url": ISSUE_URL, "state": "OPEN",
                              "body": f"<!-- {GUARD_MARKER}: regime_sizing_x -->"}])
    g, _ = _guard(_report(_lever("regime_sizing")), sh)
    assert g.run() == 0
    assert sum(1 for c in sh.cmds if c[:3] == ["gh", "issue", "create"]) == 1


def test_lever_ids_are_validated() -> None:
    assert validate_lever_id("doubtful_sizing") == "doubtful_sizing"
    for bad in ("../x", "A", "x y", ""):
        with pytest.raises(PromotionError):
            validate_lever_id(bad)


def test_body_renders_server_values_safely() -> None:
    lever = _lever("regime_sizing")
    report = {**_report(lever), "method_version": "<script>"}
    body = render_guard_body(lever, report)
    assert "<script>" not in body and "| method | — |" in body


def test_malformed_registry_response_fails() -> None:
    agi = FakeAgi({"levers": "nope"})
    g = LeverGuard(promoter=Promoter(client=agi.client(), run=FakeShell()))
    with pytest.raises(er.AltAgiHTTPError):
        g.run()
