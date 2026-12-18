"""Claim parsing: the alt-agi claim payload -> ``Claim`` (window, split, overrides)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

PHASES = ("primary", "replication", "forward")
# what runners before v1.7 asked for (alt-agi's default when the claim has no body)
LEGACY_PHASES = ("primary", "replication")
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class ClaimError(Exception):
    """The claim response could not be interpreted."""


# ---------------------------------------------------------------------------
# Claim parsing
# ---------------------------------------------------------------------------


@dataclass
class Claim:
    experiment_id: str
    claim_id: str
    phase: str
    start: date
    end: date
    in_sample_end: date
    oos_start: date
    overrides: dict[str, Any]
    catalog_version: str | None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    # live paper account equity every arm is sized at (pinned per experiment; set by
    # execute_claim before any engine run — compute_arms refuses a claim without it)
    account_equity: Decimal | None = None
    equity_note: str = ""
    # contract v1.7 forward runs: the old (pre-promotion) values the baseline restores;
    # ``overrides`` then holds the promoted values. None for primary / replication.
    baseline_overrides: dict[str, Any] | None = None
    # regime playbook variant ({"when", "set"}; overrides then empty). Both arms are
    # measured on the sessions where ``when`` held only (backtest/regime.py).
    playbook: dict[str, Any] | None = None

    @property
    def expires_at(self) -> datetime | None:
        v = self.raw.get("claim_expires_at")
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
        except ValueError:
            return None
        return dt if dt is None or dt.tzinfo else None


def _d(v: Any, what: str) -> date:
    try:
        return date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError) as exc:
        raise ClaimError(f"bad {what}: {v!r}") from exc


def split_dates(start: date, end: date, in_sample_frac: float = 0.7) -> tuple[date, date]:
    """(in_sample_end, oos_start) = first 70% / last 30% of NYSE trading days."""
    from backtest.calendar import trading_days  # noqa: PLC0415
    days = trading_days(start, end)
    if len(days) < 2:
        raise ClaimError(f"window {start}..{end} has fewer than 2 trading days")
    # int() (floor) exactly like alt-agi's split, so both sides agree on the boundary
    k = min(max(1, int(len(days) * in_sample_frac)), len(days) - 1)
    return days[k - 1], days[k]


def claim_ids(payload: Any) -> tuple[str | None, str | None]:
    """(experiment_id, claim_id) from a claim payload — the ONE extractor used by both
    parse_claim and the failure path. Values are raw (validated by parse_claim)."""
    if not isinstance(payload, dict):
        return None, None
    exp: dict[str, Any] = (payload["experiment"] if isinstance(payload.get("experiment"), dict)
                           else payload)
    exp_id = exp.get("experiment_id") or exp.get("id") or payload.get("experiment_id")
    claim_id = payload.get("claim_id") or exp.get("claim_id")
    return (str(exp_id) if exp_id else None), (str(claim_id) if claim_id else None)


def parse_claim(payload: dict[str, Any]) -> Claim:
    """Accept the v1.1 claim shape; fall back to experiment.evaluation_plan (v1)."""
    exp_id, claim_id = claim_ids(payload)
    if not exp_id or not claim_id:
        raise ClaimError("claim has no experiment_id / claim_id")
    if not SAFE_ID.match(exp_id):
        raise ClaimError(f"experiment_id {exp_id[:40]!r} is not path-safe")
    exp: dict[str, Any] = (payload["experiment"] if isinstance(payload.get("experiment"), dict)
                           else payload)
    phase = str(payload.get("phase") or exp.get("phase") or "primary")
    if phase not in PHASES:
        raise ClaimError(f"unknown phase {phase[:40]!r}")
    variant = payload.get("variant") or exp.get("variant") or {}
    overrides = variant.get("overrides") if isinstance(variant, dict) else None
    if not isinstance(overrides, dict):
        raise ClaimError("claim has no variant.overrides")
    playbook = variant.get("playbook") if isinstance(variant, dict) else None
    if playbook is not None and (not isinstance(playbook, dict) or overrides):
        raise ClaimError("a playbook claim needs variant.playbook {when, set} and empty overrides")
    baseline_overrides: dict[str, Any] | None = None
    if phase == "forward" and playbook:
        pass  # forward playbook: baseline = no playbook, variant = the playbook
    elif phase == "forward":
        # v1.7: baseline = the old values, variant = the promoted values (alt-agi never
        # hands out a forward claim without an old value for every promoted parameter)
        base = payload.get("baseline")
        baseline_overrides = base.get("overrides") if isinstance(base, dict) else None
        if (not isinstance(baseline_overrides, dict) or not overrides
                or set(baseline_overrides) != set(overrides)):
            raise ClaimError("forward claim needs baseline.overrides (old values) for exactly "
                             "the promoted parameters")
    plan = exp.get("evaluation_plan") or {}
    window = payload.get("window") or plan.get("window") or {}
    if not window.get("start") or not window.get("end"):
        raise ClaimError("claim has no window start/end")
    start, end = _d(window["start"], "window.start"), _d(window["end"], "window.end")
    if end < start:
        raise ClaimError("window end before start")
    if window.get("in_sample_end") and window.get("out_of_sample_start"):
        ise = _d(window["in_sample_end"], "in_sample_end")
        oss = _d(window["out_of_sample_start"], "out_of_sample_start")
    elif window.get("split_date") or plan.get("split_date"):
        oss = _d(window.get("split_date") or plan.get("split_date"), "split_date")
        ise = oss - timedelta(days=1)
    else:
        ise, oss = split_dates(start, end)
    if not (start <= ise < oss <= end):
        raise ClaimError(f"bad split {ise}/{oss} for window {start}..{end}")
    return Claim(
        experiment_id=str(exp_id), claim_id=str(claim_id),
        phase=phase,
        start=start, end=end, in_sample_end=ise, oos_start=oss, overrides=overrides,
        catalog_version=(payload.get("catalog_version")
                         or (variant.get("catalog_version") if isinstance(variant, dict)
                             else None)),
        raw=payload, baseline_overrides=baseline_overrides, playbook=playbook or None,
    )


def phase_dir(claim: Claim) -> str:
    """Per-claim work directory name: the phase, or ``forward-<window end>`` (a promoted
    experiment gets a forward claim every few weeks; each keeps its own results)."""
    return f"forward-{claim.end.isoformat()}" if claim.phase == "forward" else claim.phase
