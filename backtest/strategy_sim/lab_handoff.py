"""Strategy Lab codegen handoff (alt-agi spec 0017), run on the host by the lab runner.

For each approved spec in alt-agi (``GET /v1/lab/specs``):

1. **No issue yet:** open an ``agent-strategy`` issue on alt-backend whose body carries the StrategySpec in
   a fenced ```json block (the engineer's ``implement-strategy`` task reads it), then record the issue in
   alt-agi (``POST /v1/lab/specs/{id}/issue``).
2. **Issue, no build yet:** look for the engineer's open PR on ``agent/strategy-<package>``. Once the
   *Strategy PR gate* workflow passed on its head commit, register that full sha
   (``POST /v1/lab/specs/{id}/build``): alt-agi queues the development trial, pinned to it.

Nothing here merges, approves or edits code. GitHub goes through the host's ``gh`` CLI.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

STRATEGY_LABEL = "agent-strategy"
GATE_WORKFLOW = "Strategy PR gate"
ACTIVE_STATES = ("APPROVED", "BUILDING")

Gh = Callable[[Sequence[str], str | None], str]


def _gh(argv: Sequence[str], stdin: str | None = None) -> str:
    return subprocess.run(["gh", *argv], input=stdin, capture_output=True, text=True, check=True,
                          timeout=120).stdout


class LabApi(Protocol):
    def specs(self) -> list[dict[str, Any]]: ...
    def set_issue(self, spec_id: str, issue_url: str) -> None: ...
    def set_build(self, spec_id: str, commit: str, pr_url: str) -> None: ...


def branch_for(package: str) -> str:
    return f"agent/strategy-{package.replace('_', '-')}"


def issue_body(spec_row: dict[str, Any]) -> str:
    spec = spec_row["spec"]
    return (
        f"The owner approved this StrategySpec in #lab (alt-agi spec `{spec_row['spec_id']}`, idea "
        f"`{spec_row['idea_id']}`, digest `{spec_row['digest']}`). The engineer agent implements it as one "
        f"package under `app/strategies/{spec['package']}/` on branch `{branch_for(spec['package'])}`; the "
        "strategy PR gate and the conformance kit judge it, then the lab runner runs the pre-registered "
        "trial in the sandbox. Nobody merges before a passing trial.\n\n"
        f"```json\n{json.dumps(spec, indent=2, sort_keys=True)}\n```\n"
    )


@dataclass
class GitHubCli:
    repo: str
    run: Gh = _gh

    def create_issue(self, title: str, body: str) -> str:
        out = self.run(["issue", "create", "-R", self.repo, "--title", title, "--label", STRATEGY_LABEL,
                        "--body-file", "-"], body)
        url = out.strip().splitlines()[-1] if out.strip() else ""
        if "/issues/" not in url:
            raise RuntimeError(f"gh issue create returned no issue url: {out[:200]!r}")
        return url

    def open_pr(self, branch: str) -> dict[str, Any] | None:
        out = self.run(["pr", "list", "-R", self.repo, "--head", branch, "--state", "open",
                        "--json", "number,url,headRefOid"], None)
        prs = json.loads(out or "[]")
        return prs[0] if prs else None

    def gate_passed(self, number: int) -> bool:
        out = self.run(["pr", "checks", str(number), "-R", self.repo, "--json", "workflow,state"], None)
        checks = [c for c in json.loads(out or "[]") if c.get("workflow") == GATE_WORKFLOW]
        return bool(checks) and all(c.get("state") == "SUCCESS" for c in checks)


def handoff(api: LabApi, gh: GitHubCli) -> list[dict[str, str]]:
    """One pass over the approved specs; returns what it did (for the log)."""
    done: list[dict[str, str]] = []
    for s in api.specs():
        if s.get("idea_state") not in ACTIVE_STATES or s.get("commit_sha"):
            continue
        spec = s["spec"]
        if not s.get("issue_url"):
            title = f"Implement strategy {spec['strategy_id']} {spec['version']} (Strategy Lab)"
            url = gh.create_issue(title, issue_body(s))
            api.set_issue(s["spec_id"], url)
            done.append({"spec_id": s["spec_id"], "action": "issue", "url": url})
            continue
        pr = gh.open_pr(branch_for(spec["package"]))
        if pr is None:
            continue
        if not gh.gate_passed(int(pr["number"])):
            done.append({"spec_id": s["spec_id"], "action": "waiting-for-gate", "url": pr["url"]})
            continue
        api.set_build(s["spec_id"], str(pr["headRefOid"]), str(pr["url"]))
        done.append({"spec_id": s["spec_id"], "action": "build", "url": pr["url"],
                     "commit": str(pr["headRefOid"])})
    return done
