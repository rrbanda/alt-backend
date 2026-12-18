"""Lever guard — proposes switching off an alt-agi lever that alt-agi measured as HURTS.

alt-agi computes, per AI lever, whether it helps realized P&L
(``GET /v1/analytics/levers``, computed from the worker's recorded
``orb_decision_attribution.lever_effects``). When an alt-agi lever is ``active`` and its
value verdict is ``HURTS`` (the whole bootstrap CI of the mean session effect is below
0), this opens a PR on rrbanda/alt-backend adding the lever id to
``ALT_AGI_LEVERS_DISABLED`` in ``kube/configmap.yaml``, and regenerates
``kube/k8s/base/generated.yaml``. The PR is never merged automatically. A human merges
it, and the change takes effect at the next deploy, because the worker reads the setting
at session start.

The guard only removes AI influence. Every lever is reduce-only, so switching one off
returns that step to the strategy's own rule sizing. Rule levers (``source: rule``) and
ids the worker does not know (``app.orb_utilities.AGI_LEVERS``) are never touched.

Idempotent: a PR is found by its head branch ``lever-guard/<lever_id>`` whose body
carries the exact marker ``<!-- alt-agi-lever-guard: <lever_id> -->``. Any such PR
(open, merged, or closed unmerged) means nothing to do. A closed one means the operator
declined, so the guard does not re-propose it. To re-arm the guard, delete the branch.
A lever already listed in production's ``ALT_AGI_LEVERS_DISABLED`` is skipped (merged
and awaiting deploy, or switched off by hand). An existing remote branch is never
force-pushed over (``Promoter._open_branch_pr``).
"""

from __future__ import annotations

import importlib.util
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from backtest.experiment_catalog import PromotionError
from backtest.experiment_promoter import Promoter
from backtest.experiment_runner import REPO_ROOT

logger = logging.getLogger(__name__)

GUARD_MARKER = "alt-agi-lever-guard"
CONFIGMAP = "kube/configmap.yaml"
GENERATED = "kube/k8s/base/generated.yaml"
_LEVER_ID = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_MARKER_RE = re.compile(r"<!-- " + re.escape(GUARD_MARKER) + r": ([^\s<>]+) -->")
_DISABLED_LINE = re.compile(r'^(?P<indent>[ \t]+)ALT_AGI_LEVERS_DISABLED: "(?P<val>[^"\n]*)"[ \t]*$', re.M)


def _agi_levers() -> frozenset[str]:
    from app.orb_utilities import AGI_LEVERS  # noqa: PLC0415 — the worker's own registry

    return AGI_LEVERS


def guard_marker_line(lever_id: str) -> str:
    return f"<!-- {GUARD_MARKER}: {lever_id} -->"


def body_has_guard_marker(body: str | None, lever_id: str) -> bool:
    return lever_id in _MARKER_RE.findall(body or "")


def guard_branch_for(lever_id: str) -> str:
    if not _LEVER_ID.match(lever_id):
        raise PromotionError(f"lever id {lever_id!r} is not branch-safe")
    return f"lever-guard/{lever_id}"


def disabled_in(configmap_text: str) -> list[str]:
    m = _DISABLED_LINE.search(configmap_text)
    if not m:
        raise PromotionError(f'{CONFIGMAP}: no ALT_AGI_LEVERS_DISABLED: "<ids>" line')
    return [p.strip() for p in m.group("val").split(",") if p.strip()]


def plan_disable_edits(lever_id: str, read: Callable[[str], str],
                       render_generated: Callable[[Callable[[str], str]], str]) -> dict[str, str]:
    """Minimal edit: add ``lever_id`` to ALT_AGI_LEVERS_DISABLED (sorted, deduplicated) and
    regenerate the k8s manifest from the edited sources."""
    text = read(CONFIGMAP)
    if len(_DISABLED_LINE.findall(text)) != 1:
        raise PromotionError(f"{CONFIGMAP}: expected exactly one ALT_AGI_LEVERS_DISABLED line")
    current = disabled_in(text)
    if lever_id in current:
        raise PromotionError(f"{lever_id} is already disabled in {CONFIGMAP}")
    new_val = ",".join(sorted({*current, lever_id}))
    new_text = _DISABLED_LINE.sub(lambda m: f'{m.group("indent")}ALT_AGI_LEVERS_DISABLED: "{new_val}"',
                                  text, count=1)
    if disabled_in(new_text) != new_val.split(","):
        raise PromotionError("configmap edit did not round-trip")

    def _read_edited(path: str) -> str:
        return new_text if path == CONFIGMAP else read(path)

    return {CONFIGMAP: new_text, GENERATED: render_generated(_read_edited)}


def _render_generated_from(repo_dir: Any) -> Callable[[Callable[[str], str]], str]:
    """scripts/gen_k8s.generate loaded from ``repo_dir`` (scripts/ is not a package)."""
    path = repo_dir / "scripts" / "gen_k8s.py"
    spec = importlib.util.spec_from_file_location("_lever_guard_gen_k8s", path)
    if spec is None or spec.loader is None:
        raise PromotionError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return lambda read: str(mod.generate(read))


def _token(v: Any) -> str:
    """A server value rendered only if it is a plain token (dates, version ids)."""
    t = str(v or "")[:64]
    return t if t and re.fullmatch(r"[A-Za-z0-9._:-]+", t) else "—"


def _num(v: Any) -> str:
    if isinstance(v, bool) or v is None:
        return "—"
    if isinstance(v, (int, float)):
        return f"{v:g}" if isinstance(v, float) else str(v)
    return "—"


def render_guard_body(lever: dict[str, Any], report: dict[str, Any], edits: dict[str, str]) -> str:
    lid = str(lever["lever_id"])
    v = lever.get("value") or {}
    sig = v.get("significance") or {}
    win = report.get("window") or {}
    rows = [
        ("verdict", "HURTS"),
        ("evaluable sessions", _num(v.get("evaluable_sessions"))),
        ("applied trades", _num(v.get("applied_trades"))),
        ("sessions helped / hurt", f"{_num(v.get('sessions_helped'))} / {_num(v.get('sessions_hurt'))}"),
        ("mean session effect (USD)", _num(sig.get("mean"))),
        (f"{_num(sig.get('confidence'))} CI", f"[{_num(sig.get('ci_low'))}, {_num(sig.get('ci_high'))}]"),
        ("total effect (USD)", _num(lever.get("total_effect"))),
        ("shares removed", _num(lever.get("shares_removed"))),
        ("method", _token(report.get("method_version"))),
    ]
    lines = [
        guard_marker_line(lid),
        f"## Switch off AI lever `{lid}`",
        "",
        "alt-agi's lever registry (`GET /v1/analytics/levers`, deterministic) measured this lever as "
        "**HURTS**: the whole bootstrap confidence interval of its mean per-session P&L effect is "
        "below zero. The effect of each lever step is measured from the worker's recorded "
        "`lever_effects` joined to realized trades (identical-fill assumption, gross P&L).",
        "",
        "| | |",
        "|---|---|",
        *[f"| {k} | {val} |" for k, val in rows],
        "",
        f"Window: {_token(win.get('first_session'))} → {_token(win.get('last_session'))} (paper).",
        "",
        "### Change",
        f"`ALT_AGI_LEVERS_DISABLED` in `{CONFIGMAP}` → `{disabled_in(edits[CONFIGMAP])}`; "
        f"`{GENERATED}` regenerated.",
        "",
        "- Reduce-only: with the lever off, that sizing step uses the strategy's own rules. "
        "Nothing else changes: no stops, exits or open positions are affected.",
        "- Takes effect at the next deploy (`ansible/deploy.yml`, outside 07:30–16:15 ET). "
        "The worker reads the setting at session start.",
        "- To turn the lever back on later, remove it from `ALT_AGI_LEVERS_DISABLED`.",
        "",
        "Opened by the nightly lever guard (`backtest/lever_guard.py`). Never merged automatically.",
    ]
    return "\n".join(lines) + "\n"


@dataclass
class LeverGuard:
    promoter: Promoter
    environment: str = "paper"
    actions: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def _find_pr(self, lever_id: str) -> dict[str, Any] | None:
        prs = self.promoter._head_prs(guard_branch_for(lever_id),
                                      lambda b: body_has_guard_marker(b, lever_id))
        for want in ("OPEN", "MERGED", "CLOSED"):
            for pr in prs:
                if str(pr.get("state", "")).upper() == want:
                    return pr
        return None

    def candidates(self, report: dict[str, Any]) -> list[dict[str, Any]]:
        known = _agi_levers()
        out = []
        for lv in report.get("levers") or []:
            if not isinstance(lv, dict):
                continue
            lid = str(lv.get("lever_id") or "")
            verdict = str((lv.get("value") or {}).get("verdict") or "")
            # size levers only: switching OFF a skip lever (catalyst_veto,
            # eligibility_exclusion) would ADD trades — never proposed automatically
            if (verdict == "HURTS" and lv.get("source") == "alt-agi"
                    and lv.get("kind", "size") == "size"
                    and lv.get("observed_mode") == "active" and lid in known):
                out.append(lv)
        return out

    def process(self, lever: dict[str, Any], report: dict[str, Any]) -> None:
        lid = str(lever["lever_id"])
        branch = guard_branch_for(lid)
        prod = (self.promoter.repo_dir / CONFIGMAP).read_text()
        if lid in disabled_in(prod):
            self.actions.append(f"{lid}: already in ALT_AGI_LEVERS_DISABLED (awaiting deploy?)")
            return
        existing = self._find_pr(lid)
        if existing:
            self.actions.append(f"{lid}: {str(existing.get('state')).lower()} PR {existing.get('url')}")
            return
        render = _render_generated_from(self.promoter.repo_dir)
        url = self.promoter._open_branch_pr(
            branch, prefix="lever-guard-",
            edit=lambda read: plan_disable_edits(lid, read, render),
            body=lambda edits: render_guard_body(lever, report, edits),
            title=f"levers: switch off {lid} (alt-agi verdict HURTS)",
            commit_body=f"{GUARD_MARKER}: {lid}\n\nalt-agi lever registry verdict HURTS for an "
                        "active alt-agi lever; reduce-only switch-off, never merged automatically.")
        logger.warning("lever_guard_pr_opened lever=%s url=%s", lid, url)
        self.actions.append(f"{lid}: opened {url}")
        try:  # best effort: the PR itself is the durable signal
            self.promoter.client.post_alert(
                "lever_guard_switch_off_proposed",
                f"alt-agi measured AI lever {lid} as HURTS; switch-off PR opened (never merged "
                f"automatically): {url}", severity="warning", lever_id=lid, pr_url=url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("lever_guard_alert_failed lever=%s err=%s", lid, type(exc).__name__)

    def run(self) -> int:
        report = self.promoter.client.get_levers(self.environment)
        cands = self.candidates(report)
        for lv in cands:
            try:
                self.process(lv, report)
            except Exception as exc:  # noqa: BLE001 — one lever never blocks the others
                msg = f"{lv.get('lever_id')}: {type(exc).__name__}: {exc}"
                logger.error("lever guard failed — %s", msg)
                self.failures.append(msg)
        verdicts = {str(lv.get("lever_id")): str((lv.get("value") or {}).get("verdict"))
                    for lv in report.get("levers") or [] if isinstance(lv, dict)}
        for a in self.actions:
            logger.info("%s", a)
        logger.info("lever guard: verdicts %s; %d HURTS candidate(s), %d failure(s)",
                    json.dumps(verdicts, sort_keys=True), len(cands), len(self.failures))
        return 1 if self.failures else 0


__all__ = ["GUARD_MARKER", "LeverGuard", "REPO_ROOT", "disabled_in", "plan_disable_edits",
           "render_guard_body"]
