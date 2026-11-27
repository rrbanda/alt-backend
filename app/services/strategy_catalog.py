"""AR-001: discovery by intended holding horizon, independent of scan cadence."""

from typing import Literal

from app.research import alt_mom as _alt_mom
from app.services import ranked_opening as _ranked
from app.services import session_scan
from app.services import strategy_execution_policy as _execution_policy
from app.services.bracket_certification import EXECUTION as _EXECUTION_BRACKET
from app.services.bracket_certification import STANDING as _STANDING_BRACKET
from app.services.momentum_lifecycle import next_step as _next_step

Horizon = Literal["DAY", "WEEK", "MONTH"]

# Proof mechanism identifier stored in standing_grant.policy()["mechanical"].
# Defined here so the execution registry is self-contained.
_PROOF_AAPL_ONE_SHARE = "AAPL_ONE_SHARE_PRIOR_CLOSE_ATR_V1"

# Legacy bracket modes that require the trading gate to be OPEN before dispatch.
# Registered strategies use permitted() for authorization instead of this gate.
# NATIVE_BRACKET_V1 is intentionally excluded — it has independent gate logic.
EXECUTION_GATE_MODES: frozenset[str] = frozenset({_EXECUTION_BRACKET})


def versions():
    """Account strategy choices. Selection schedules scans, not orders."""
    return [
        dict(
            strategyId="ALT-MOM-01",
            version=session_scan.MOMENTUM,
            scheduledSelection=True,
            name="ALT-MOM-01 · Momentum breakout",
            status="RESEARCH_ONLY",
            evidenceId=None,
            profile=dict(
                holdingHorizon="WEEK",
                overnight=True,
                maxHoldingSessions=15,
                scanCadence="AFTER_SESSION_CLOSE",
                universe="DATED_US_LISTED_COMMON_STOCKS",
                signalSource="DAILY_MOMENTUM_BREAKOUT_AND_EARNINGS_CALENDAR",
                entryWindow="NEXT_SESSION_AUTHORIZED_0930_OR_0945_ET",
                exitPolicy="FIXED_2R_TARGET_ATR_STOP_OR_SESSION_15_OR_EARNINGS",
            ),
        ),
    ]


def registry() -> dict[str, object]:
    """Internal dispatch map: version string → scanner callable.

    Being in this registry authorizes scan dispatch only. Execution authority
    requires a separately issued grant that names the same version explicitly.
    """
    return {v["version"]: session_scan.scan for v in versions()}


def execution_registry() -> dict[str, dict]:
    """Internal registry: version string → execution policy metadata.

    Maps each strategy version to the execution profile it uses.
    Being registered here enables execution routing (dispatch_fence checks
    grant.policy["version"] against this; standing_swing routes by bracket_profile).

    Being registered does NOT grant execution authority — that still requires a
    separately issued grant naming the same version explicitly.

    Keys per entry:
      bracket_profile  — value used in grant.policy["swingProcedure"] and
                         position.terms["plan"]["groupMode"]
      grant_version    — the exact version string dispatch_fence verifies in
                         grant.policy["version"]
      proof_mechanism  — the mechanical receipt proof type required before entry
                         (None = no proof required for this strategy)
    """
    return {
        session_scan.MOMENTUM: {
            "bracket_profile": _STANDING_BRACKET,       # "ALT_MOM_STANDING_RANKED_BRACKET_V1"
            "grant_version": session_scan.MOMENTUM,     # "ALT-MOM-01.1.0.0"
            "proof_mechanism": _PROOF_AAPL_ONE_SHARE,   # "AAPL_ONE_SHARE_PRIOR_CLOSE_ATR_V1"
            "execution_policy": _execution_policy,      # bounded_entry, size_limits, decide_exit
            "scan_fn": _alt_mom.scan,                   # re-runs scan for execution verification
            "allocate_fn": _alt_mom.allocate,           # computes position allocations from quotes
            "archive_fn": _ranked.archive,              # loads the dated scan archive for this strategy
            "cancel_window": (10, 0),                   # (hour, minute) ET to cancel unfilled entry
            "lifecycle_fn": _next_step,                 # position state machine (ENTRY→OCO→CLOSED)
            "opening_profile": _ranked.PROFILE,         # canonical signing namespace for RankedOpenings
        },
    }


def discover(horizon: Horizon | None):
    items = [s for s in versions() if horizon is None or s["profile"]["holdingHorizon"] == horizon]
    return dict(
        items=items,
        nextCursor=None,
        requestedHorizon=horizon,
        discoveryStatus="AVAILABLE" if items else "NO_COMPATIBLE_STRATEGY",
    )
