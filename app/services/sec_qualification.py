"""AR-002/006: strategy-side evidence gate, before any financial writes.

A deployed research release pins the reviewed report, policy and independent
review. Neither a mutable Strategy.status nor an owner's trading grant is proof
of qualification. No released STRAT-002 study exists in this build.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqlalchemy import select

from app.models.backtest import RegisteredWindow, ResearchTrial
from app.research.decisions import digest
from app.research.sec_yoy import BASIC_VERSION, VERSION


@dataclass(frozen=True)
class ReviewedRelease:
    trial_id: str
    report_digest: str
    study_digest: str
    parameter_digest: str
    independent_review_ref: str
    expires_at: datetime


# Change only with independently approved E03 evidence in the reviewed build.
# No HTTP or environment-variable override.
RELEASES: dict[str, ReviewedRelease] = {}


def reviewed_study(report, window, release, version):
    """Bind the reviewed observations to the same chronological study that was registered."""
    from app.research.register_study import Study
    from app.research.sec_basic_entry import POLICY as BASIC
    from app.research.sec_portfolio import POLICY as COSTED
    from app.services.day_execution import STUDY_POLICY

    try:
        study = Study.model_validate(report["study"])
        if (
            study.strategyVersion != version
            or digest(study.model_dump(mode="json")) != release.study_digest
            or study.parameterDigest != release.parameter_digest
            or release.parameter_digest
            != digest(
                STUDY_POLICY
                if version == STUDY_POLICY["selection"]
                else BASIC
                if version == BASIC_VERSION
                else COSTED
            )
            or window.registry_id != f"{study.studyId}:{len(study.windows)}"
            or window.dataset != study.windows[-1].datasetDigest
        ):
            return False
        results = report["windowComparisons"]
        if len(results) != len(study.windows):
            return False
        for registered, measured in zip(study.windows, results, strict=True):
            if any(measured[k] != v for k, v in registered.model_dump(mode="json").items()):
                return False
            for k in ("netPortfolioReturn", "spyTotalReturn"):
                if not Decimal(str(measured[k])).is_finite():
                    return False
        return True
    except (KeyError, ValueError, TypeError, InvalidOperation):
        return False


def passed_gates(gates):
    """Release report contains normalized DEC-15 values, not just PASS labels."""
    required = {
        ("closed_trades", "DEVELOPMENT"): (">=", "100"),
        ("closed_trades", "HOLDOUT"): (">=", "30"),
        ("net_expectancy", "HOLDOUT"): (">", "0.15"),
        ("win_rate", "HOLDOUT"): (">", "0.35"),
        ("profit_factor", "HOLDOUT"): (">", "1.3"),
        ("max_drawdown", "HOLDOUT"): ("<", "0.20"),
        ("sharpe", "HOLDOUT"): (">", "0.5"),
        ("walk_forward_efficiency", "VALIDATION"): (">", "0.50"),
    }
    seen = set()
    try:
        for g in gates:
            key = (g["name"], g["population"])
            if key in seen or g["status"] != "PASS":
                return False
            seen.add(key)
            if key not in required:
                continue
            op, threshold = required[key]
            n = Decimal(str(g["value"]))
            limit = Decimal(threshold)
            if not n.is_finite():
                return False
            if key[0] == "closed_trades" and n != n.to_integral_value():
                return False
            if key[0] in {"max_drawdown", "win_rate"} and not 0 <= n <= 1:
                return False
            if not ({">=": n >= limit, ">": n > limit, "<": n < limit}[op]):
                return False
    except (KeyError, TypeError, InvalidOperation):
        return False
    return required.keys() <= seen


async def require(db, scope, version, now=None):
    def reject():
        raise HTTPException(
            409,
            {
                "error": "STRATEGY_QUALIFICATION_REQUIRED",
                "message": "No current reviewed paper qualification for this version.",
            },
        )

    release = RELEASES.get(version)
    now = now or datetime.now(UTC)
    if (
        version not in {VERSION, BASIC_VERSION, "STRAT-003-ORB.iex-v2"}
        or not release
        or not release.independent_review_ref
        or release.expires_at.utcoffset() is None
        or now >= release.expires_at
    ):
        reject()
    row = (
        await db.execute(
            select(ResearchTrial, RegisteredWindow)
            .join(
                RegisteredWindow,
                (ResearchTrial.registry_id == RegisteredWindow.registry_id)
                & (ResearchTrial.scope == RegisteredWindow.scope)
                & (ResearchTrial.mode == RegisteredWindow.mode),
            )
            .where(
                ResearchTrial.id == release.trial_id,
                ResearchTrial.scope == scope,
                ResearchTrial.mode == "PAPER",
                ResearchTrial.state == "COMPLETE",
                RegisteredWindow.phase == "LOCKED_HOLDOUT",
            )
            .with_for_update(read=True)
        )
    ).one_or_none()
    if not row:
        reject()
    trial, window = row
    report = trial.report or {}
    if (
        digest(report) != release.report_digest
        or report.get("reportId") != trial.id
        or report.get("assignedStatus") != "PAPER_ELIGIBLE"
        or report.get("lockedHoldout") is not True
        or report.get("strategyVersion") != version
        or report.get("parameterDigest") != release.parameter_digest
        or report.get("datasetDigest") != window.dataset
        or report.get("trialRegistryId") != window.registry_id
        or trial.terms.get("window") != "LOCKED_HOLDOUT"
        or trial.terms.get("registration") != window.terms
        or window.terms.get("strategyVersion") != version
        or window.terms.get("studyDigest") != release.study_digest
        or window.terms.get("parameterDigest") != release.parameter_digest
        or report.get("benchmark") != "SPY_TOTAL_RETURN"
        or not isinstance(report.get("evidenceRefs"), list)
        or release.independent_review_ref not in report["evidenceRefs"]
        or not reviewed_study(report, window, release, version)
        or not passed_gates(report.get("gates", []))
    ):
        reject()
    return release
