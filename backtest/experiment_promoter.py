"""Experiment promoter — turns PROMOTABLE experiments into OPEN alt-backend PRs.

Contract v1.1: ``GET /v1/experiments/promotions`` lists PROMOTABLE / PR_OPENED
experiments. For each PROMOTABLE one this opens (never merges) a PR on
rrbanda/alt-backend containing exactly the catalog overrides, applied as a minimal
textual edit at the production locations in ``experiment_catalog.PROMOTION_MAP``, and
posts the URL to ``/promotion-pr``. For PR_OPENED ones it syncs merged/closed state to
``/promotion-status``. Idempotent: an existing PR is found by its head branch
``experiment/<id>`` whose body carries the exact marker
``<!-- alt-agi-experiment-id: <id> -->`` (no body search). The PR body embeds alt-agi's
server-rendered proof card; the agent's hypothesis is never copied from the item (it can
carry account data from the proposing run) and appears only inside the proof card when
that run read public data only. No proof card, no PR (fail closed, retried nightly).
An existing remote branch is never force-pushed
over: reused if its tree is identical, otherwise a conflict.

Unmapped parameters, drifted production values or non-matching patterns fail safe:
nothing is pushed, the reason is logged and the exit code is non-zero.

Contract v1.7 reversals (``run_reversals``): ``GET /v1/experiments/reversals`` lists
REVERSAL_PROPOSED / REVERSAL_PR_OPENED experiments (the forward run found the promoted
change WORSE at every corner). For REVERSAL_PROPOSED this opens (never merges) a REVERT PR
on branch ``experiment-revert/<id>`` with marker ``<!-- alt-agi-experiment-revert: <id> -->``
— the exact inverse minimal edit restoring the old values at the same PROMOTION_MAP
locations (``plan_revert_edits``: production must still hold the promoted values, the edit
must compile and re-applying the promoted values must give back the original files) — and
posts it to ``/reversal-pr``; REVERSAL_PR_OPENED is synced to ``/reversal-status`` (merged
→ REVERTED, closed unmerged → MONITORING resumes). Same rules as promotions: head-branch
lookup + exact marker only, an OPEN or MERGED PR is reused, an existing remote branch is
never force-pushed over (reused only with an identical tree, else a conflict for a human),
agent text fenced. A branch whose PRs are all closed unmerged belongs to an earlier
reversal cycle (alt-agi resumed monitoring after it): a new PR is opened on it.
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
    PLAYBOOK_LIVE_RULES,
    PROMOTION_MAP,
    SPECS_BY_NAME,
    PromotionError,
    build_catalog,
    current_values,
    engine_features,
    fidelity_gaps,
    not_backtestable,
    plan_edits,
    plan_playbook_edits,
    plan_playbook_revert,
    plan_revert_edits,
)
from backtest.experiment_runner import REPO_ROOT, SAFE_ID, AltAgiClient

logger = logging.getLogger(__name__)

TOKEN_ENV = "ALT_AGI_EXPERIMENT_PROMOTER_TOKEN"
DEFAULT_GITHUB_REPO = "rrbanda/alt-backend"
MARKER = "alt-agi-experiment-id"
REVERT_MARKER = "alt-agi-experiment-revert"
_SAFE_ID = SAFE_ID  # one definition, shared with the runner (filesystem paths)
_PR_URL = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/pull/\d+")
_MARKER_RE = re.compile(r"<!-- " + re.escape(MARKER) + r": ([^\s<>]+) -->")
_REVERT_MARKER_RE = re.compile(r"<!-- " + re.escape(REVERT_MARKER) + r": ([^\s<>]+) -->")
_ZWSP = "\u200b"

Runner = Callable[[Sequence[str], Path | None], str]


def run_cmd(cmd: Sequence[str], cwd: Path | None = None) -> str:
    res = subprocess.run(list(cmd), cwd=cwd, capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} failed "
                           f"(exit {res.returncode}): {res.stderr.strip()[:500]}")
    return res.stdout


def marker_line(experiment_id: str) -> str:
    return f"<!-- {MARKER}: {experiment_id} -->"


def body_has_marker(body: str | None, experiment_id: str) -> bool:
    """True iff the body carries the exact marker for this id (exp-1 never matches
    exp-10's marker)."""
    return experiment_id in _MARKER_RE.findall(body or "")


def revert_marker_line(experiment_id: str) -> str:
    return f"<!-- {REVERT_MARKER}: {experiment_id} -->"


def body_has_revert_marker(body: str | None, experiment_id: str) -> bool:
    return experiment_id in _REVERT_MARKER_RE.findall(body or "")


def neutralize(text: Any, limit: int = 4000) -> str:
    """Agent-written text fenced in a code block that cannot ping, link or carry a
    marker: @-mentions and #/GH- references get a zero-width space, HTML comments and
    the experiment-id marker word are broken, and the fence is longer than any
    backtick run in the text (so it cannot be closed early)."""
    t = str(text or "").strip()[:limit] or "(none given)"
    t = t.replace("<!--", "<" + _ZWSP + "!--").replace("@", "@" + _ZWSP)
    t = re.sub(re.escape(MARKER), MARKER[:7] + _ZWSP + MARKER[7:], t, flags=re.IGNORECASE)
    t = re.sub(re.escape(REVERT_MARKER), REVERT_MARKER[:7] + _ZWSP + REVERT_MARKER[7:], t,
               flags=re.IGNORECASE)
    t = re.sub(r"#(?=[0-9A-Za-z])", "#" + _ZWSP, t)
    t = re.sub(r"\b(GH)-(?=\d)", "\\1-" + _ZWSP, t, flags=re.IGNORECASE)
    longest = max((len(m) for m in re.findall(r"`+", t)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{t}\n{fence}"


def branch_for(experiment_id: str) -> str:
    if not _SAFE_ID.match(experiment_id):
        raise PromotionError(f"experiment id {experiment_id!r} is not branch-safe")
    return f"experiment/{experiment_id}"


def revert_branch_for(experiment_id: str) -> str:
    if not _SAFE_ID.match(experiment_id):
        raise PromotionError(f"experiment id {experiment_id!r} is not branch-safe")
    return f"experiment-revert/{experiment_id}"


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


def _proof_section(proof_md: str | None) -> list[str]:
    """alt-agi's proof card (server-rendered, public-safe). The agent's hypothesis is NOT
    copied from the promotion item: it can carry account data from the proposing run's
    context, so it appears only via the proof card, which withholds it unless that run
    read public data only."""
    if not proof_md:
        return ["## Proof card", "", "_alt-agi proof card unavailable._", ""]
    return ["## Proof card (alt-agi, server-rendered)", "", proof_md.strip(), ""]


def render_pr_body(item: dict[str, Any], edits: dict[str, str], proof_md: str | None = None) -> str:
    exp_id = str(item.get("experiment_id"))
    variant = item.get("variant") or {}
    overrides = variant.get("overrides") or {}
    cur = item.get("current_values") or current_values()
    lines = [
        marker_line(exp_id),
        f"{MARKER}: {exp_id}",
        "",
        "Automated promotion PR from the alt-agi experiment loop. The experiment passed "
        "its pre-registered evaluation on the primary window AND an independent, "
        "non-overlapping replication window. **Never merged by automation** — merging "
        "this PR is the promotion (alt-agi records PROMOTED); closing it records REJECTED.",
        "",
        "## Change (production preset overrides)",
        "",
        "| parameter | current | new | production location(s) |",
        "|---|---|---|---|",
    ]
    for name, v in overrides.items():
        locs = ", ".join(f"`{loc.file}` {loc.symbol}" for loc in PROMOTION_MAP[name].locations)
        lines.append(f"| `{name}` | `{json.dumps(cur.get(name))}` | `{json.dumps(v)}` | {locs} |")
    playbook = variant.get("playbook")
    if isinstance(playbook, dict):
        when = str(playbook.get("when"))
        lines = lines[:-4] + [
            f"## Change (regime playbook — only on `{when}` sessions)",
            "",
            f"Adds a `{when}` entry to `RULE_MANIFEST[\"regime_playbooks\"]` "
            "(`app/research/alt_orb.py`). The worker applies it at session start when its own "
            f"pre-session regime check reports `{when}`; every other session is unchanged. "
            "The experiment measured both arms on those sessions only.",
            "",
            "| parameter | current | on regime sessions | live rule |",
            "|---|---|---|---|",
        ]
        for name, v in (playbook.get("set") or {}).items():
            rule = PLAYBOOK_LIVE_RULES.get(name, name)
            lines.append(f"| `{name}` | `{json.dumps(cur.get(name))}` | `{json.dumps(v)}` | "
                         f"`{rule}` |")
    lines += ["", f"Files touched: {', '.join(f'`{p}`' for p in sorted(edits))}", "",
              f"- catalog_version: `{variant.get('catalog_version')}`", ""]
    lines += _proof_section(proof_md)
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
        "fills: " + ("entries follow the live confirm + bounded-limit path on 1-minute bars "
                     "(backtest/live_entry.py)." if engine_features().live_entry else
                     "entries are modelled as stops at the OR boundary, not the live "
                     "confirm + bounded-limit entry."),
        "- Data: Alpaca SIP bars from the 2016-01-04 → 2023-02-28 cache; live RVOL is an "
        "IEX ratio and the live universe comes from the 09:25 premarket scan.",
        "- Not modelled by the backtest (live behaviour may interact with this change):",
    ]
    lines += [f"  - {x}" for x in not_backtestable()]
    lines += ["- Baseline vs live fidelity gaps (can bias the comparison):"]
    lines += [f"  - {x}" for x in fidelity_gaps()]
    lines += ["", "Review the diff for side effects on the order path before merging; run "
              "the backend test suite."]
    return "\n".join(lines) + "\n"


def _safe_pr_url(v: Any) -> str | None:
    m = _PR_URL.fullmatch(str(v or ""))
    return m.group(0) if m else None


def render_revert_body(item: dict[str, Any], edits: dict[str, str], proof_md: str | None = None) -> str:
    exp_id = str(item.get("experiment_id"))
    promoted = item.get("promoted_values") or {}
    revert_to = item.get("revert_to") or {}
    promo_pr = _safe_pr_url(item.get("promotion_pr_url"))
    lines = [
        revert_marker_line(exp_id),
        f"{REVERT_MARKER}: {exp_id}",
        "",
        "Automated REVERT PR from the alt-agi experiment loop (contract v1.7 forward "
        "confirmation). The promoted change was re-tested on the sessions traded since its "
        "merge and came out WORSE at every fidelity corner with p < 0.05 over at least the "
        "pre-registered minimum of forward trading days. **Never merged by automation** — "
        "merging this PR records REVERTED; closing it resumes forward monitoring.",
        "",
        f"- promotion PR: {promo_pr or '_unknown_'}",
        f"- promoted at: `{item.get('promoted_at')}`",
        f"- forward verdict: **{_fmt(item.get('forward_verdict')) or 'unknown'}** over "
        f"`{_fmt(item.get('forward_days'))}` forward trading days",
    ]
    mv = item.get("forward_mode_verdicts")
    if isinstance(mv, dict):
        lines += [f"- per-corner verdicts: `{json.dumps(mv, sort_keys=True)}`"]
    lines += [
        "",
        "## Change (restores the pre-promotion values)",
        "",
        "| parameter | promoted (now) | restored | production location(s) |",
        "|---|---|---|---|",
    ]
    for name in sorted(revert_to):
        locs = ", ".join(f"`{loc.file}` {loc.symbol}" for loc in PROMOTION_MAP[name].locations)
        lines.append(f"| `{name}` | `{json.dumps(promoted.get(name))}` | "
                     f"`{json.dumps(revert_to[name])}` | {locs} |")
    lines += ["", f"Files touched: {', '.join(f'`{p}`' for p in sorted(edits))} (the exact "
              "inverse of the promotion edit)", ""]
    lines += _proof_section(proof_md)
    lines += ["## Evidence", ""]
    lines += _result_section("Latest forward window", item.get("forward_result"))
    hist = item.get("forward_history")
    if hist:
        lines += ["<details><summary>Forward history</summary>", "", "```json",
                  json.dumps(hist, indent=2, sort_keys=True, default=str)[:20000], "```",
                  "</details>", ""]
    lines += [
        "## Caveats",
        "",
        "- Forward results are **BAR_MODELED** on Alpaca SIP bars for the forward window "
        "(separate forward cache), replayed with the current engine; live fills, the "
        "premarket scan universe and IEX RVOL differ (see the result notes).",
        "- Baseline vs live fidelity gaps (can bias the comparison):",
    ]
    lines += [f"  - {x}" for x in fidelity_gaps()]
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
    def _head_prs(self, branch: str, has_marker: Callable[[Any], bool]) -> list[dict[str, Any]]:
        out = self.run(["gh", "pr", "list", "--repo", self.github_repo, "--head", branch,
                        "--state", "all", "--json", "url,state,body"], None)
        # Only the head branch is trusted, AND the body must carry the exact marker.
        # No body-search fallback: body text is partly agent-written and GitHub search
        # is fuzzy (exp-1 also finds exp-10), so a search hit could be spoofed.
        return [dict(pr) for pr in json.loads(out or "[]") if has_marker(pr.get("body"))]

    def find_pr(self, experiment_id: str) -> dict[str, Any] | None:
        prs = self._head_prs(branch_for(experiment_id),
                             lambda b: body_has_marker(b, experiment_id))
        return prs[0] if prs else None

    def find_revert_pr(self, experiment_id: str) -> dict[str, Any] | None:
        """The revert PR of the CURRENT reversal cycle: an OPEN or MERGED PR on
        ``experiment-revert/<id>`` carrying the exact revert marker. PRs closed unmerged
        are earlier cycles (alt-agi resumed monitoring after them) and are ignored."""
        prs = self._head_prs(revert_branch_for(experiment_id),
                             lambda b: body_has_revert_marker(b, experiment_id))
        for want in ("OPEN", "MERGED"):
            for pr in prs:
                if str(pr.get("state", "")).upper() == want:
                    return pr
        return None

    def _remote_branch_sha(self, branch: str) -> str | None:
        out = self.run(["git", "-C", str(self.repo_dir), "ls-remote", "--heads", "origin",
                        f"refs/heads/{branch}"], None)
        for line in (out or "").splitlines():
            sha, _, ref = line.partition("\t")
            if ref.strip() == f"refs/heads/{branch}" and sha.strip():
                return sha.strip()
        return None

    def pr_state(self, pr_url: str) -> str:
        out = self.run(["gh", "pr", "view", pr_url, "--repo", self.github_repo,
                        "--json", "state"], None)
        return str(json.loads(out).get("state", "")).upper()

    # -- create --------------------------------------------------------------
    def _proof(self, exp_id: str) -> str:
        """Fail closed: no proof card, no PR (retried on the next nightly run)."""
        try:
            return self.client.get_proof_markdown(exp_id)
        except Exception as exc:
            raise PromotionError(f"alt-agi proof card unavailable for {exp_id}: {exc}") from exc

    def open_pr(self, item: dict[str, Any]) -> str:
        exp_id = str(item["experiment_id"])
        playbook = (item.get("variant") or {}).get("playbook")
        if isinstance(playbook, dict):
            return self._open_playbook_pr(item, playbook)
        overrides = (item.get("variant") or {}).get("overrides") or {}
        if not overrides:
            raise PromotionError("promotion item has no variant.overrides")
        cur = current_values()
        for name in overrides:
            want = (item.get("current_values") or {}).get(name, cur.get(name))
            if name in cur and want != cur[name]:
                raise PromotionError(
                    f"{name}: experiment baseline {want!r} != production {cur[name]!r}")
        summary = ", ".join(f"{k}={json.dumps(v)}" for k, v in overrides.items())
        proof = self._proof(exp_id)
        return self._open_branch_pr(
            branch_for(exp_id), prefix="exp-promote-",
            edit=lambda read: plan_edits(overrides, read),
            body=lambda edits: render_pr_body(item, edits, proof),
            title=f"experiment({exp_id}): {summary}"[:240],
            commit_body=f"{MARKER}: {exp_id}\n\nAutomated promotion of an alt-agi experiment "
                        "that passed primary + replication evaluation (BAR_MODELED).")

    def _open_playbook_pr(self, item: dict[str, Any], playbook: dict[str, Any]) -> str:
        exp_id = str(item["experiment_id"])
        if (item.get("variant") or {}).get("overrides"):
            raise PromotionError("a playbook promotion has empty variant.overrides")
        summary = f"playbook {playbook.get('when')}: " + ", ".join(
            f"{k}={json.dumps(v)}" for k, v in sorted((playbook.get("set") or {}).items()))
        proof = self._proof(exp_id)
        return self._open_branch_pr(
            branch_for(exp_id), prefix="exp-promote-",
            edit=lambda read: plan_playbook_edits(playbook, read),
            body=lambda edits: render_pr_body(item, edits, proof),
            title=f"experiment({exp_id}): {summary}"[:240],
            commit_body=f"{MARKER}: {exp_id}\n\nAutomated promotion of an alt-agi regime "
                        "playbook that passed primary + replication evaluation on its regime "
                        "sessions (BAR_MODELED).")

    def open_revert_pr(self, item: dict[str, Any]) -> str:
        exp_id = str(item["experiment_id"])
        playbook = item.get("playbook") or (item.get("variant") or {}).get("playbook")
        if isinstance(playbook, dict):
            proof = self._proof(exp_id)
            return self._open_branch_pr(
                revert_branch_for(exp_id), prefix="exp-revert-",
                edit=lambda read: plan_playbook_revert(playbook, read),
                body=lambda edits: render_revert_body(item, edits, proof),
                title=f"revert experiment({exp_id}): remove {playbook.get('when')} playbook"[:240],
                commit_body=f"{REVERT_MARKER}: {exp_id}\n\nAutomated revert of a promoted "
                            "regime playbook the forward confirmation found WORSE at every "
                            "corner (BAR_MODELED).")
        promoted = item.get("promoted_values")
        revert_to = item.get("revert_to")
        if not isinstance(promoted, dict) or not isinstance(revert_to, dict) or not revert_to:
            raise PromotionError("reversal item has no promoted_values / revert_to")
        unknown = [n for n in revert_to if n not in SPECS_BY_NAME]
        if unknown:
            raise PromotionError(f"unknown parameters {unknown}")
        summary = ", ".join(f"{k}={json.dumps(v)}" for k, v in sorted(revert_to.items()))
        proof = self._proof(exp_id)
        return self._open_branch_pr(
            revert_branch_for(exp_id), prefix="exp-revert-",
            edit=lambda read: plan_revert_edits(revert_to, promoted, read),
            body=lambda edits: render_revert_body(item, edits, proof),
            title=f"revert experiment({exp_id}): {summary}"[:240],
            commit_body=f"{REVERT_MARKER}: {exp_id}\n\nAutomated revert of a promoted alt-agi "
                        "experiment that the forward confirmation found WORSE at every "
                        "corner (BAR_MODELED).")

    def _open_branch_pr(self, branch: str, *, prefix: str,
                        edit: Callable[[Callable[[str], str]], dict[str, str]],
                        body: Callable[[dict[str, str]], str], title: str,
                        commit_body: str) -> str:
        repo = str(self.repo_dir)
        self.run(["git", "-C", repo, "fetch", "origin", "main"], None)
        wt = Path(tempfile.mkdtemp(prefix=prefix))
        try:
            self.run(["git", "-C", repo, "worktree", "add", "-B", branch, str(wt),
                      "origin/main"], None)
            edits = edit(lambda p: (wt / p).read_text())
            for path, text in edits.items():
                (wt / path).write_text(text)
            body_file = wt / ".git-pr-body.md"
            body_file.write_text(body(edits))
            self.run(["git", "-C", str(wt), "add", "--", *sorted(edits)], None)
            self.run(["git", "-C", str(wt), "commit", "-m", title, "-m", commit_body], None)
            remote = self._remote_branch_sha(branch)
            if remote is None:
                # lease on "must not exist": never overwrites a branch created meanwhile
                self.run(["git", "-C", str(wt), "push", f"--force-with-lease={branch}:",
                          "-u", "origin", branch], None)
            else:
                # left by an earlier run (e.g. pushed, PR create failed): reuse it only
                # if its tree is exactly ours, else it is a conflict for a human
                self.run(["git", "-C", str(wt), "fetch", "origin", remote], None)
                ours = self.run(["git", "-C", str(wt), "rev-parse", "HEAD^{tree}"],
                                None).strip()
                theirs = self.run(["git", "-C", str(wt), "rev-parse", f"{remote}^{{tree}}"],
                                  None).strip()
                if not ours or ours != theirs:
                    raise PromotionError(
                        f"remote branch {branch} exists with different content "
                        f"({remote[:12]}); not overwriting. If it is left over from a PR "
                        f"that was closed unmerged, delete it (git push origin --delete "
                        f"{branch}) and the next nightly run will open a fresh PR")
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

    # -- reversals (contract v1.7) ---------------------------------------------
    def _sync_revert(self, exp_id: str, pr_url: str) -> None:
        state = self.pr_state(pr_url)
        if state in ("MERGED", "CLOSED"):
            self.client.post_reversal_status(exp_id, pr_url, state.lower())
            self.actions.append(f"{exp_id}: revert PR {state.lower()} → synced")

    def process_reversal(self, item: dict[str, Any]) -> None:
        exp_id = str(item.get("experiment_id") or "")
        status = str(item.get("status") or "")
        if status == "REVERSAL_PR_OPENED" and item.get("reversal_pr_url"):
            self._sync_revert(exp_id, str(item["reversal_pr_url"]))
            return
        if status != "REVERSAL_PROPOSED":
            return
        existing = self.find_revert_pr(exp_id)
        if existing:
            url = str(existing["url"])
            self.client.post_reversal_pr(exp_id, url)
            self.actions.append(f"{exp_id}: existing revert PR {url} recorded")
            if str(existing.get("state", "")).upper() == "MERGED":
                self._sync_revert(exp_id, url)
            return
        url = self.open_revert_pr(item)
        self.client.post_reversal_pr(exp_id, url)
        self.actions.append(f"{exp_id}: opened revert {url}")

    def run_reversals(self) -> int:
        items = self.client.get_reversals()
        n_fail = len(self.failures)
        for item in items:
            exp_id = item.get("experiment_id")
            try:
                self.process_reversal(item)
            except Exception as exc:  # noqa: BLE001 — one item never blocks the others
                msg = f"{exp_id}: {type(exc).__name__}: {exc}"
                logger.error("reversal failed — %s", msg)
                self.failures.append(msg)
        for a in self.actions:
            logger.info("%s", a)
        logger.info("reversals: %d items, %d failures", len(items), len(self.failures) - n_fail)
        return 1 if len(self.failures) > n_fail else 0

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
