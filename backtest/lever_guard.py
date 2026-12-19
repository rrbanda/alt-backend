"""Lever guard — asks the deploy repo to switch off an alt-agi lever measured as HURTS.

alt-agi computes, per AI lever, whether it helps realized P&L
(``GET /v1/analytics/levers``, from the worker's recorded
``orb_decision_attribution.lever_effects``). When an alt-agi lever is ``active`` and its
value verdict is ``HURTS`` (the whole bootstrap CI of the mean session effect is below 0),
this opens an **issue** on the deploy repo (rrbanda/alt-infra) asking for the lever id to be
added to the worker's ``ALT_AGI_LEVERS_DISABLED`` setting, with the evidence.

It never edits the deploy repo and knows nothing about its layout. Where that setting lives
and how it is deployed is alt-infra's business. The worker reads the setting at session
start, so the change takes effect at the next deploy.

The guard only removes AI influence. Every lever is reduce-only, so switching one off
returns that step to the strategy's own rule sizing. Rule levers (``source: rule``), skip
levers, and ids the worker does not know (``app.orb_utilities.AGI_LEVERS``) are never
proposed.

Idempotent: an issue is found by the exact marker ``<!-- alt-agi-lever-guard: <lever_id> -->``
in its body. Any such issue, open or closed, means nothing to do: a closed one means the
operator applied or declined it, so the guard does not re-propose it. A lever already
switched off stops being ``active`` in alt-agi's registry, so it is no longer a candidate.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from backtest.experiment_catalog import PromotionError
from backtest.experiment_promoter import Promoter
from backtest.experiment_runner import REPO_ROOT

logger = logging.getLogger(__name__)

GUARD_MARKER = "alt-agi-lever-guard"
_LEVER_ID = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_MARKER_RE = re.compile(r"<!-- " + re.escape(GUARD_MARKER) + r": ([^\s<>]+) -->")


def _agi_levers() -> frozenset[str]:
    from app.orb_utilities import AGI_LEVERS  # noqa: PLC0415 — the worker's own registry

    return AGI_LEVERS


def guard_marker_line(lever_id: str) -> str:
    return f"<!-- {GUARD_MARKER}: {lever_id} -->"


def body_has_guard_marker(body: str | None, lever_id: str) -> bool:
    return lever_id in _MARKER_RE.findall(body or "")


def validate_lever_id(lever_id: str) -> str:
    if not _LEVER_ID.match(lever_id):
        raise PromotionError(f"lever id {lever_id!r} is not a valid lever id")
    return lever_id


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


def render_guard_body(lever: dict[str, Any], report: dict[str, Any]) -> str:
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
        "### Requested change",
        f"Add `{lid}` to the alt-backend worker's `ALT_AGI_LEVERS_DISABLED` setting, then deploy "
        "(outside market hours). The worker reads it at session start.",
        "",
        "- Reduce-only: with the lever off, that sizing step uses the strategy's own rules. "
        "Nothing else changes: no stops, exits or open positions are affected.",
        "- To turn the lever back on later, remove it from `ALT_AGI_LEVERS_DISABLED`.",
        "",
        "Opened by alt-backend's nightly lever guard (`backtest/lever_guard.py`). It never edits "
        "this repo. Close this issue once the change is deployed, or to decline it.",
    ]
    return "\n".join(lines) + "\n"


@dataclass
class LeverGuard:
    promoter: Promoter
    environment: str = "paper"
    actions: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def _find_issue(self, lever_id: str) -> dict[str, Any] | None:
        out = self.promoter.run(
            ["gh", "issue", "list", "--repo", self.promoter.github_repo, "--state", "all",
             "--search", f"{GUARD_MARKER}: {lever_id} in:body", "--limit", "50",
             "--json", "number,state,url,body"], None)
        issues: list[dict[str, Any]] = [i for i in json.loads(out or "[]")
                                        if isinstance(i, dict)
                                        and body_has_guard_marker(i.get("body"), lever_id)]
        for want in ("OPEN", "CLOSED"):
            for issue in issues:
                if str(issue.get("state", "")).upper() == want:
                    return issue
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
        lid = validate_lever_id(str(lever["lever_id"]))
        existing = self._find_issue(lid)
        if existing:
            self.actions.append(f"{lid}: {str(existing.get('state')).lower()} issue {existing.get('url')}")
            return
        url = self.promoter.run(
            ["gh", "issue", "create", "--repo", self.promoter.github_repo,
             "--title", f"levers: switch off {lid} (alt-agi verdict HURTS)",
             "--body", render_guard_body(lever, report)], None).strip()
        # The issue (GitHub notifies the repo owner) is the durable signal. alt-agi's
        # ops-alert endpoint is not available to the promoter principal, so the guard logs.
        logger.warning("lever_guard_issue_opened lever=%s url=%s", lid, url)
        self.actions.append(f"{lid}: opened {url}")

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


__all__ = ["GUARD_MARKER", "LeverGuard", "REPO_ROOT", "render_guard_body", "validate_lever_id"]
