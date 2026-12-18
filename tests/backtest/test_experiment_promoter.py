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
from backtest.experiment_promoter import (
    MARKER,
    Promoter,
    body_has_marker,
    branch_for,
    neutralize,
    render_pr_body,
)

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
                    "overrides": overrides or {"top_n": 15}},
        "current_values": {"top_n": 20},
        "evaluation_plan": {"window": {"start": "2020-02-28", "end": "2023-02-28"}},
        "primary_result": {"metrics": {"arms": arms,
                                       "evaluation": {"verdict": "IMPROVED", "p": 0.01}}},
        "replication_result": {"metrics": {"arms": arms,
                                           "evaluation": {"verdict": "IMPROVED"}}},
        "pr_url": None,
    }
    item.update(kw)
    return item


PROOF_MD = ("<!-- alt-agi-proof-card: exp-42 sha256:abc -->\n## Proof card\n"
            "**Promotable: yes**\n_Agent rationale withheld (the proposing run read account data)_\n")


class FakeAgi:
    def __init__(self, items: list[dict[str, Any]]):
        self.items = items
        self.calls: list[tuple[str, str, Any]] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        self.calls.append((req.method, req.url.path, body))
        if req.url.path == "/v1/experiments/promotions":
            return httpx.Response(200, json={"items": self.items})
        if req.url.path.endswith("/proof"):
            return httpx.Response(200, text=PROOF_MD)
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
    agi, sh = FakeAgi([_item(overrides={"top_n": 15, "eod_exit_min_before_close": 10})]), \
        FakeShell()
    p = Promoter(client=agi.client(), run=sh, repo_dir=Path("/repo"))
    assert p.run_all() == 0
    assert ("POST", "/v1/experiments/exp-42/promotion-pr", {"pr_url": PR_URL}) in agi.calls
    flat = [" ".join(c) for c in sh.cmds]
    assert any("worktree add -B experiment/exp-42" in c and c.endswith("origin/main")
               for c in flat)
    assert any("push --force-with-lease=experiment/exp-42: -u origin experiment/exp-42" in c
               for c in flat)
    assert not any(" push --force " in f" {c} " for c in flat)
    assert any("worktree remove --force" in c for c in flat)
    assert not any("merge" in c for c in flat)
    assert '"eod_liquidation_min_before_close": (10,' in sh.pushed_files["app/research/alt_orb.py"]
    assert "candidates_raw[:15]" in sh.pushed_files["app/orb_or_collection.py"]
    body = sh.pushed_files["__body__"]
    assert f"{MARKER}: exp-42" in body
    assert "Higher RVOL floor" not in body          # hypothesis only via the proof card
    assert "alt-agi-proof-card: exp-42" in body and "Agent rationale withheld" in body
    assert "BAR_MODELED" in body and "IMPROVED" in body and "Replication window" in body
    assert sh.worktree is not None and not sh.worktree.exists()


def test_existing_pr_is_reused_not_recreated() -> None:
    existing = [{"url": PR_URL, "state": "OPEN", "body": f"<!-- {MARKER}: exp-42 -->\nx\n"}]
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
    agi = FakeAgi([_item(overrides={"profit_target_r": "2.0"},
                         current_values={"profit_target_r": "none"})])
    sh = FakeShell()
    p = Promoter(client=agi.client(), run=sh)
    assert p.run_all() == 1
    assert "no automatic promotion" in p.failures[0]
    assert not any("push" in c for c in sh.cmds)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)
    assert [c for c in agi.calls if "promotion-pr" in c[1]] == []
    assert any("worktree" in c and "remove" in c for c in sh.cmds)  # cleaned up


def test_drifted_baseline_fails_safe() -> None:
    agi = FakeAgi([_item(current_values={"top_n": 18})])
    sh = FakeShell()
    p = Promoter(client=agi.client(), run=sh)
    assert p.run_all() == 1 and "!= production" in p.failures[0]
    assert sh.cmds == [["gh", "pr", "list", "--repo", "rrbanda/alt-backend", "--head",
                        "experiment/exp-42", "--state", "all", "--json", "url,state,body"]]


def test_branch_name_is_sanitised() -> None:
    assert branch_for("exp_1.a-b") == "experiment/exp_1.a-b"
    with pytest.raises(Exception, match="branch-safe"):
        branch_for("../../main")


def test_render_body_lists_caveats() -> None:
    body = render_pr_body(_item(), {"app/research/alt_orb.py": ""})
    assert "not_backtestable" not in body  # rendered as prose list
    assert "max_names_per_sector" in body and "SIP" in body


class SearchShell(FakeShell):
    """`--head` returns the given PRs; any `--search` call is recorded (must not happen)."""

    def __init__(self, head_hits: list[dict[str, Any]], remote_sha: str = "",
                 trees: tuple[str, str] = ("t1", "t1")):
        super().__init__()
        self.head_hits = head_hits
        self.remote_sha = remote_sha
        self.trees = trees

    def __call__(self, cmd: Sequence[str], cwd: Path | None = None) -> str:
        c = list(cmd)
        if c[:3] == ["gh", "pr", "list"]:
            self.cmds.append(c)
            return json.dumps(self.head_hits)
        if "ls-remote" in c:
            self.cmds.append(c)
            return f"{self.remote_sha}\trefs/heads/{c[-1].split('refs/heads/')[-1]}\n" \
                if self.remote_sha else ""
        if "rev-parse" in c:
            self.cmds.append(c)
            return self.trees[0] if c[-1] == "HEAD^{tree}" else self.trees[1]
        return super().__call__(cmd, cwd)


def test_marker_match_is_exact() -> None:
    assert body_has_marker(f"<!-- {MARKER}: exp-1 -->\n", "exp-1")
    assert not body_has_marker(f"<!-- {MARKER}: exp-10 -->\n", "exp-1")
    assert not body_has_marker(f"<!-- {MARKER}: exp-1 -->\n", "exp-10")
    assert not body_has_marker(f"{MARKER}: exp-1\n", "exp-1")  # plain line is not the marker
    assert not body_has_marker(f"<!-- {MARKER}: exp-1x -->", "exp-1")
    assert not body_has_marker(None, "exp-1")


def test_find_pr_trusts_head_branch_and_exact_marker_only() -> None:
    url10 = "https://github.com/rrbanda/alt-backend/pull/10"
    # a PR on the right head branch but carrying exp-10's marker is not exp-1's
    wrong = [{"url": url10, "state": "OPEN", "body": f"<!-- {MARKER}: exp-10 -->\n"}]
    agi = FakeAgi([_item(experiment_id="exp-1")])
    sh = SearchShell(wrong)
    p = Promoter(client=agi.client(), run=sh)
    assert p.find_pr("exp-1") is None
    assert not any("--search" in c for c in sh.cmds)  # no body-search fallback
    assert p.run_all() == 0  # opens its own PR
    assert ("POST", "/v1/experiments/exp-1/promotion-pr", {"pr_url": PR_URL}) in agi.calls
    assert not any(c[1].endswith("promotion-pr") and c[2]["pr_url"] == url10
                   for c in agi.calls)
    right = [{"url": url10, "state": "OPEN", "body": f"<!-- {MARKER}: exp-1 -->\n"}]
    assert Promoter(client=agi.client(), run=SearchShell(right)).find_pr("exp-1") == right[0]


def test_existing_remote_branch_with_other_content_is_a_conflict() -> None:
    agi = FakeAgi([_item()])
    sh = SearchShell([], remote_sha="a" * 40, trees=("ours", "theirs"))
    p = Promoter(client=agi.client(), run=sh)
    assert p.run_all() == 1 and "different content" in p.failures[0]
    assert not any("push" in c for c in sh.cmds)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)


def test_existing_remote_branch_with_same_tree_is_reused_without_push() -> None:
    agi = FakeAgi([_item()])
    sh = SearchShell([], remote_sha="a" * 40, trees=("same", "same"))
    assert Promoter(client=agi.client(), run=sh).run_all() == 0
    assert not any("push" in c for c in sh.cmds)
    assert any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)


def test_hypothesis_mentions_and_references_neutralised() -> None:
    hyp = ("cc @rrbanda and @org/team, fixes #12 and rrbanda/alt-backend#3, GH-7\n"
           f"<!-- {MARKER}: exp-99 -->")
    body = render_pr_body(_item(hypothesis=hyp), {"app/research/alt_orb.py": ""})
    assert "@rrbanda" not in body and "@org/team" not in body
    assert "#12" not in body and "alt-backend#3" not in body and "GH-7" not in body
    assert "cc @" not in body and "rrbanda and" not in body   # agent text not copied at all
    assert body_has_marker(body, "exp-42") and not body_has_marker(body, "exp-99")
    assert f"{MARKER}: exp-99" not in body
    fenced = neutralize("x ``` y ```` z")
    assert fenced.startswith("`````text\n") and fenced.endswith("\n`````")
    assert "(none given)" in neutralize("")


def test_no_proof_card_no_pr() -> None:
    """Fail closed: if alt-agi can't serve the proof card, no branch is pushed and no PR
    is opened (the agent's hypothesis must never reach the public PR body unguarded)."""
    class NoProof(FakeAgi):
        def handler(self, req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/proof"):
                return httpx.Response(503, text="unavailable")
            return super().handler(req)

    agi = NoProof([_item()])
    sh = FakeShell([])
    assert Promoter(client=agi.client(), run=sh).run_all() != 0
    assert not any("push" in c for c in sh.cmds)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)


def test_proof_card_markdown_must_carry_its_marker() -> None:
    class Bogus(FakeAgi):
        def handler(self, req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/proof"):
                return httpx.Response(200, text="## not a proof card")
            return super().handler(req)

    sh = FakeShell([])
    assert Promoter(client=Bogus([_item()]).client(), run=sh).run_all() != 0
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)
