"""AR-001: discovery by intended holding horizon, independent of scan cadence."""

from typing import Literal

from app.research import day_breakout, sec_yoy
from app.services import session_scan, strategy_agent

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
                entryWindow="NEXT_SESSION_0945_ET",
                exitPolicy="FIXED_2R_TARGET_ATR_STOP_OR_SESSION_15_OR_EARNINGS",
            ),
        ),
    ]


def report_version(strategy_id):
    for s in (*versions(), session_scan.REGISTRY, sec_yoy.REGISTRY, sec_yoy.BASIC_REGISTRY,
              day_breakout.REGISTRY, strategy_agent.REGISTRY):
        if s["strategyId"] == strategy_id:
            return s["version"]
    return None


def discover(horizon: Horizon | None):
    items = [s for s in versions() if horizon is None or s["profile"]["holdingHorizon"] == horizon]
    return dict(
        items=items,
        nextCursor=None,
        requestedHorizon=horizon,
        discoveryStatus="AVAILABLE" if items else "NO_COMPATIBLE_STRATEGY",
    )
