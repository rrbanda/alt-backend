"""experiments-promote: idempotent PR creation and PR-state sync (fake gh/git/alt-agi)."""
from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from backtest import experiment_runner as er
from backtest.experiment_catalog import build_catalog
from backtest.experiment_promoter import MARKER, Promoter, branch_for, render_pr_body

REPO = Path(__file__).resolve().parents[2]
PR_URL = "https://github.com/rrbanda/alt-backend/pull/77"


def _item(status: str = "PROMOTABLE", overrides: dict[str, Any] | None = None,
          **kw: Any) -> dict[str, Any]:
    arms = {a: {s: {"n_trades": 1200, "expectancy_r": 0.05} for s in
                ("full", "in_sample", "out_of_sample")} for a in ("baseline", "variant")}
    item = {
        "experiment_id": "exp-42", "status": status, "hypothesis": "Higher RVOL floor",
        "variant": {"base_preset": "production",
                    "catalog_version": build_catalog()["catalog_version"],
                    "overrides": overrides or {"rvol_min": 1.5}},
        "current_values": {"rvol_min": 1.0},
        "evaluation_plan": {"window": {"start": "2020-02-28", "end": "2023-02-28"}},
        "primary_result": {"metrics": {"arms": arms,
                                       "evaluation": {"verdict": "IMPROVED", "p": 0.01}}},
        "replication_result": {"metrics": {"arms": arms,
                                           "evaluation": {"verdict": "IMPROVED"}}},
        "pr_url": None,
    }
    item.update(kw)
    return item


class FakeAgi:
    def __init__(self, items: list[dict[str, Any]]):
        self.items = items
        self.calls: list[tuple[str, str, Any]] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        self.calls.append((req.method, req.url.path, body))
        if req.url.path == "/v1/experiments/promotions":
            return httpx.Response(200, json={"items": self.items})
        return httpx.Response(200, json={"created": True})

    def client(self) -> er.AltAgiClient:
        return er.AltAgiClient("http://agi", "tok", transport=httpx.MockTransport(self.handler))


class FakeShell:
    """Records commands; `git worktree add` copies the real files the edit touches."""

    def __init__(self, existing: list[dict[str, Any]] | None = None, state: str = "OPEN"):
        self.cmds: list[list[str]] = []
        self.existing = existing or []
        self.state = state
        self.worktree: Path | None = None
        self.pushed_files: dict[str, str] = {}

    def __call__(self, cmd: Sequence[str], cwd: Path | None = None) -> str:
        c = list(cmd)
        self.cmds.append(c)
        if c[:3] == ["gh", "pr", "list"]:
            return json.dumps(self.existing)
        if c[:3] == ["gh", "pr", "view"]:
            return json.dumps({"state": self.state})
        if c[:3] == ["gh", "pr", "create"]:
            body = Path(c[c.index("--body-file") + 1]).read_text()
            self.pushed_files["__body__"] = body
            return PR_URL + "\n"
        if "worktree" in c and "add" in c:
            wt = Path(c[-2])
            self.worktree = wt
            for rel in ("app/research/alt_orb.py", "app/orb_or_collection.py"):
                (wt / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(REPO / rel, wt / rel)
        if "commit" in c and self.worktree is not None:
            for rel in ("app/research/alt_orb.py", "app/orb_or_collection.py"):
                self.pushed_files[rel] = (self.worktree / rel).read_text()
        return ""


def test_opens_pr_and_records_url() -> None:
    agi, sh = FakeAgi([_item(overrides={"rvol_min": 1.5, "top_n": 15})]), FakeShell()
    p = Promoter(client=agi.client(), run=sh, repo_dir=Path("/repo"))
    assert p.run_all() == 0
    assert ("POST", "/v1/experiments/exp-42/promotion-pr", {"pr_url": PR_URL}) in agi.calls
    flat = [" ".join(c) for c in sh.cmds]
    assert any("worktree add -B experiment/exp-42" in c and c.endswith("origin/main")
               for c in flat)
    assert any("push --force -u origin experiment/exp-42" in c for c in flat)
    assert any("worktree remove --force" in c for c in flat)
    assert not any("merge" in c for c in flat)
    assert 'Decimal("1.5")' in sh.pushed_files["app/research/alt_orb.py"]
    assert "candidates_raw[:15]" in sh.pushed_files["app/orb_or_collection.py"]
    body = sh.pushed_files["__body__"]
    assert f"{MARKER}: exp-42" in body and "Higher RVOL floor" in body
    assert "BAR_MODELED" in body and "IMPROVED" in body and "Replication window" in body
    assert sh.worktree is not None and not sh.worktree.exists()


def test_existing_pr_is_reused_not_recreated() -> None:
    existing = [{"url": PR_URL, "state": "OPEN", "body": f"x\n{MARKER}: exp-42\n"}]
    agi, sh = FakeAgi([_item()]), FakeShell(existing=existing)
    assert Promoter(client=agi.client(), run=sh).run_all() == 0
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)
    assert not any("worktree" in c for c in sh.cmds)
    assert ("POST", "/v1/experiments/exp-42/promotion-pr", {"pr_url": PR_URL}) in agi.calls


@pytest.mark.parametrize("state,expected", [("MERGED", "merged"), ("CLOSED", "closed")])
def test_syncs_pr_state(state: str, expected: str) -> None:
    agi = FakeAgi([_item(status="PR_OPENED", pr_url=PR_URL)])
    sh = FakeShell(state=state)
    assert Promoter(client=agi.client(), run=sh).run_all() == 0
    assert ("POST", "/v1/experiments/exp-42/promotion-status",
            {"pr_url": PR_URL, "state": expected}) in agi.calls


def test_open_pr_state_is_not_synced() -> None:
    agi = FakeAgi([_item(status="PR_OPENED", pr_url=PR_URL)])
    Promoter(client=agi.client(), run=FakeShell(state="OPEN")).run_all()
    assert [c for c in agi.calls if "promotion-status" in c[1]] == []


def test_unmapped_param_fails_safe_without_push() -> None:
    agi = FakeAgi([_item(overrides={"stop_mode": "atr_fraction"},
                         current_values={"stop_mode": "or_low"})])
    sh = FakeShell()
    p = Promoter(client=agi.client(), run=sh)
    assert p.run_all() == 1
    assert "no automatic promotion" in p.failures[0]
    assert not any("push" in c for c in sh.cmds)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)
    assert [c for c in agi.calls if "promotion-pr" in c[1]] == []
    assert any("worktree" in c and "remove" in c for c in sh.cmds)  # cleaned up


def test_drifted_baseline_fails_safe() -> None:
    agi = FakeAgi([_item(current_values={"rvol_min": 1.2})])
    sh = FakeShell()
    p = Promoter(client=agi.client(), run=sh)
    assert p.run_all() == 1 and "!= production" in p.failures[0]
    assert sh.cmds == [["gh", "pr", "list", "--repo", "rrbanda/alt-backend", "--head",
                        "experiment/exp-42", "--state", "all", "--json", "url,state,body"],
                       ["gh", "pr", "list", "--repo", "rrbanda/alt-backend", "--state", "all",
                        "--search", f'"{MARKER}: exp-42" in:body', "--json",
                        "url,state,body"]]


def test_branch_name_is_sanitised() -> None:
    assert branch_for("exp_1.a-b") == "experiment/exp_1.a-b"
    with pytest.raises(Exception, match="branch-safe"):
        branch_for("../../main")


def test_render_body_lists_caveats() -> None:
    body = render_pr_body(_item(), {"app/research/alt_orb.py": ""})
    assert "not_backtestable" not in body  # rendered as prose list
    assert "max_names_per_sector" in body and "SIP" in body
