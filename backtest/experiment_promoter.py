"""Experiment promoter — turns PROMOTABLE experiments into OPEN alt-backend PRs.

Contract v1.1: ``GET /v1/experiments/promotions`` lists PROMOTABLE / PR_OPENED
experiments. For each PROMOTABLE one this opens (never merges) a PR on
rrbanda/alt-backend containing exactly the catalog overrides, applied as a minimal
textual edit at the production locations in ``experiment_catalog.PROMOTION_MAP``, and
posts the URL to ``/promotion-pr``. For PR_OPENED ones it syncs merged/closed state to
``/promotion-status``. Idempotent: an existing PR is found by its head branch
``experiment/<id>`` (or the body marker) before anything is created.

Unmapped parameters, drifted production values or non-matching patterns fail safe:
nothing is pushed, the reason is logged and the exit code is non-zero.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backtest.experiment_catalog import (
    NOT_BACKTESTABLE,
    PROMOTION_MAP,
    SPECS_BY_NAME,
    PromotionError,
    build_catalog,
    current_values,
    plan_edits,
)
from backtest.experiment_runner import REPO_ROOT, AltAgiClient

logger = logging.getLogger(__name__)

TOKEN_ENV = "ALT_AGI_EXPERIMENT_PROMOTER_TOKEN"
DEFAULT_GITHUB_REPO = "rrbanda/alt-backend"
MARKER = "alt-agi-experiment-id"
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_PR_URL = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/pull/\d+")

Runner = Callable[[Sequence[str], Path | None], str]


def run_cmd(cmd: Sequence[str], cwd: Path | None = None) -> str:
    res = subprocess.run(list(cmd), cwd=cwd, capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} failed "
                           f"(exit {res.returncode}): {res.stderr.strip()[:500]}")
    return res.stdout


def branch_for(experiment_id: str) -> str:
    if not _SAFE_ID.match(experiment_id):
        raise PromotionError(f"experiment id {experiment_id!r} is not branch-safe")
    return f"experiment/{experiment_id}"


# ---------------------------------------------------------------------------
# PR body
# ---------------------------------------------------------------------------


def _find(obj: Any, key: str, depth: int = 4) -> Any:
    if depth < 0:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find(v, key, depth - 1)
            if r is not None:
                return r
    return None


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.4f}"
    return "" if v is None else str(v)


_METRIC_COLS = ("n_trades", "expectancy_r", "std_r", "hit_ratio", "profit_factor", "sharpe",
                "max_drawdown", "total_return")


def _result_section(title: str, result: Any) -> list[str]:
    out = [f"### {title}", ""]
    if not result:
        return out + ["_no result_", ""]
    verdict = _find(result, "verdict")
    out.append(f"- verdict: **{_fmt(verdict) or 'unknown'}**")
    for k in ("window", "engine_ref", "catalog_version", "baseline_config_hash",
              "variant_config_hash"):
        v = _find(result, k)
        if v is not None:
            out.append(f"- {k}: `{json.dumps(v) if isinstance(v, dict) else v}`")
    arms = _find(result, "arms")
    if isinstance(arms, dict):
        out += ["", "| arm | segment | " + " | ".join(_METRIC_COLS) + " |",
                "|---|---|" + "---|" * len(_METRIC_COLS)]
        for arm in ("baseline", "variant"):
            for seg in ("full", "in_sample", "out_of_sample"):
                m = (arms.get(arm) or {}).get(seg) or {}
                out.append(f"| {arm} | {seg} | "
                           + " | ".join(_fmt(m.get(c)) for c in _METRIC_COLS) + " |")
    ev = _find(result, "evaluation")
    if isinstance(ev, dict):
        out += ["", "Evaluation (computed by alt-agi):", ""]
        out += [f"- {k}: `{json.dumps(v)}`" for k, v in sorted(ev.items())]
    return out + [""]


def render_pr_body(item: dict[str, Any], edits: dict[str, str]) -> str:
    exp_id = str(item.get("experiment_id"))
    variant = item.get("variant") or {}
    overrides = variant.get("overrides") or {}
    cur = item.get("current_values") or current_values()
    lines = [
        f"<!-- {MARKER}: {exp_id} -->",
        f"{MARKER}: {exp_id}",
        "",
        "Automated promotion PR from the alt-agi experiment loop. The experiment passed "
        "its pre-registered evaluation on the primary window AND an independent, "
        "non-overlapping replication window. **Never merged by automation** — merging "
        "this PR is the promotion (alt-agi records PROMOTED); closing it records REJECTED.",
        "",
        "## Hypothesis",
        "",
        str(item.get("hypothesis") or "_none given_"),
        "",
        "## Change (production preset overrides)",
        "",
        "| parameter | current | new | production location(s) |",
        "|---|---|---|---|",
    ]
    for name, v in overrides.items():
        locs = ", ".join(f"`{loc.file}` {loc.symbol}" for loc in PROMOTION_MAP[name].locations)
        lines.append(f"| `{name}` | `{json.dumps(cur.get(name))}` | `{json.dumps(v)}` | {locs} |")
    lines += ["", f"Files touched: {', '.join(f'`{p}`' for p in sorted(edits))}", "",
              f"- catalog_version: `{variant.get('catalog_version')}`", ""]
    lines += ["## Evidence", ""]
    lines += _result_section("Primary window", item.get("primary_result"))
    lines += _result_section("Replication window", item.get("replication_result"))
    plan = item.get("evaluation_plan")
    if plan:
        lines += ["<details><summary>Pre-registered evaluation plan</summary>", "",
                  "```json", json.dumps(plan, indent=2, sort_keys=True), "```", "</details>",
                  ""]
    lines += [
        "## Caveats",
        "",
        "- Results are **BAR_MODELED** (1-minute bars, alt-backend backtest engine), not "
        "fills: entries are modelled as stops at the OR boundary, not the live "
        "confirm + bounded-limit entry.",
        "- Data: Alpaca SIP bars from the 2016-01-04 → 2023-02-28 cache; live RVOL is an "
        "IEX ratio and the live universe comes from the 09:25 premarket scan.",
        "- Not modelled by the backtest (live behaviour may interact with this change):",
    ]
    lines += [f"  - {x}" for x in NOT_BACKTESTABLE]
    lines += ["", "Review the diff for side effects on the order path before merging; run "
              "the backend test suite."]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# GitHub / git operations
# ---------------------------------------------------------------------------


@dataclass
class Promoter:
    client: AltAgiClient
    github_repo: str = DEFAULT_GITHUB_REPO
    repo_dir: Path = REPO_ROOT
    run: Runner = run_cmd
    failures: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)

    # -- lookup --------------------------------------------------------------
    def find_pr(self, experiment_id: str) -> dict[str, Any] | None:
        branch = branch_for(experiment_id)
        out = self.run(["gh", "pr", "list", "--repo", self.github_repo, "--head", branch,
                        "--state", "all", "--json", "url,state,body"], None)
        prs = json.loads(out or "[]")
        if not prs:
            out = self.run(["gh", "pr", "list", "--repo", self.github_repo, "--state", "all",
                            "--search", f'"{MARKER}: {experiment_id}" in:body',
                            "--json", "url,state,body"], None)
            prs = json.loads(out or "[]")
        marker = f"{MARKER}: {experiment_id}"
        for pr in prs:
            if marker in (pr.get("body") or ""):
                return dict(pr)
        return None

    def pr_state(self, pr_url: str) -> str:
        out = self.run(["gh", "pr", "view", pr_url, "--repo", self.github_repo,
                        "--json", "state"], None)
        return str(json.loads(out).get("state", "")).upper()

    # -- create --------------------------------------------------------------
    def open_pr(self, item: dict[str, Any]) -> str:
        exp_id = str(item["experiment_id"])
        branch = branch_for(exp_id)
        overrides = (item.get("variant") or {}).get("overrides") or {}
        if not overrides:
            raise PromotionError("promotion item has no variant.overrides")
        cur = current_values()
        for name in overrides:
            want = (item.get("current_values") or {}).get(name, cur.get(name))
            if name in cur and want != cur[name]:
                raise PromotionError(
                    f"{name}: experiment baseline {want!r} != production {cur[name]!r}")
        repo = str(self.repo_dir)
        self.run(["git", "-C", repo, "fetch", "origin", "main"], None)
        wt = Path(tempfile.mkdtemp(prefix="exp-promote-"))
        try:
            self.run(["git", "-C", repo, "worktree", "add", "-B", branch, str(wt),
                      "origin/main"], None)
            edits = plan_edits(overrides, lambda p: (wt / p).read_text())
            for path, text in edits.items():
                (wt / path).write_text(text)
            body = render_pr_body(item, edits)
            body_file = wt / ".git-pr-body.md"
            body_file.write_text(body)
            summary = ", ".join(f"{k}={json.dumps(v)}" for k, v in overrides.items())
            title = f"experiment({exp_id}): {summary}"[:240]
            self.run(["git", "-C", str(wt), "add", "--", *sorted(edits)], None)
            self.run(["git", "-C", str(wt), "commit", "-m", title, "-m",
                      f"{MARKER}: {exp_id}\n\nAutomated promotion of an alt-agi experiment "
                      "that passed primary + replication evaluation (BAR_MODELED)."], None)
            self.run(["git", "-C", str(wt), "push", "--force", "-u", "origin", branch], None)
            out = self.run(["gh", "pr", "create", "--repo", self.github_repo, "--base", "main",
                            "--head", branch, "--title", title, "--body-file",
                            str(body_file)], wt)
            m = _PR_URL.search(out)
            if not m:
                raise RuntimeError(f"gh pr create returned no PR url: {out.strip()[:200]}")
            return m.group(0)
        finally:
            try:
                self.run(["git", "-C", repo, "worktree", "remove", "--force", str(wt)], None)
            except Exception:  # noqa: BLE001
                logger.warning("worktree remove failed for %s", wt)
            shutil.rmtree(wt, ignore_errors=True)
            try:
                self.run(["git", "-C", repo, "branch", "-D", branch], None)
            except Exception:  # noqa: BLE001
                pass

    # -- per item ------------------------------------------------------------
    def _sync(self, exp_id: str, pr_url: str) -> None:
        state = self.pr_state(pr_url)
        if state in ("MERGED", "CLOSED"):
            self.client.post_promotion_status(exp_id, pr_url, state.lower())
            self.actions.append(f"{exp_id}: PR {state.lower()} → synced")

    def process(self, item: dict[str, Any]) -> None:
        exp_id = str(item.get("experiment_id") or "")
        status = str(item.get("status") or "")
        if status == "PR_OPENED" and item.get("pr_url"):
            self._sync(exp_id, str(item["pr_url"]))
            return
        if status != "PROMOTABLE":
            return
        unknown = [n for n in ((item.get("variant") or {}).get("overrides") or {})
                   if n not in SPECS_BY_NAME]
        if unknown:
            raise PromotionError(f"unknown parameters {unknown}")
        existing = self.find_pr(exp_id)
        if existing:
            url = str(existing["url"])
            self.client.post_promotion_pr(exp_id, url)
            self.actions.append(f"{exp_id}: existing PR {url} recorded")
            if str(existing.get("state", "")).upper() in ("MERGED", "CLOSED"):
                self._sync(exp_id, url)
            return
        url = self.open_pr(item)
        self.client.post_promotion_pr(exp_id, url)
        self.actions.append(f"{exp_id}: opened {url}")

    def run_all(self) -> int:
        items = self.client.get_promotions()
        for item in items:
            exp_id = item.get("experiment_id")
            try:
                self.process(item)
            except Exception as exc:  # noqa: BLE001 — one item never blocks the others
                msg = f"{exp_id}: {type(exc).__name__}: {exc}"
                logger.error("promotion failed — %s", msg)
                self.failures.append(msg)
        for a in self.actions:
            logger.info("%s", a)
        logger.info("promotions: %d items, %d actions, %d failures (catalog %s)", len(items),
                    len(self.actions), len(self.failures),
                    build_catalog()["catalog_version"][:12])
        return 1 if self.failures else 0
