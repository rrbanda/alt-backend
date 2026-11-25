"""AR-001: discovery by intended holding horizon, independent of scan cadence."""

from typing import Literal

from app.services import session_scan

Horizon = Literal["DAY", "WEEK", "MONTH"]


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


def discover(horizon: Horizon | None):
    items = [s for s in versions() if horizon is None or s["profile"]["holdingHorizon"] == horizon]
    return dict(
        items=items,
        nextCursor=None,
        requestedHorizon=horizon,
        discoveryStatus="AVAILABLE" if items else "NO_COMPATIBLE_STRATEGY",
    )
