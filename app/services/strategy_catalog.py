"""AR-001: discovery by intended holding horizon, independent of scan cadence."""

from typing import Literal

from app.config import settings
from app.research import day_breakout, sec_yoy
from app.research.sec_basic_entry import POLICY as BASIC
from app.services.session_scan import REGISTRY as PEAD
from app.services.strategy_agent import REGISTRY as AGENT_DAY

Horizon = Literal["DAY", "WEEK", "MONTH"]


def versions():
    common = dict(holdingHorizon="WEEK", overnight=True, exitPolicy="FIXED_STOP_OR_SESSION_LIMIT")
    pead = dict(
        **common,
        maxHoldingSessions=settings.PEAD_MAX_HOLD_SESSIONS,
        scanCadence="AFTER_SESSION_CLOSE",
        universe="DATED_SESSION_EXPORT",
        signalSource="CONSENSUS_EARNINGS_AND_DAILY_BARS",
        entryWindow="NEXT_REGULAR_SESSION_AFTER_CONFIRMATION",
    )
    sec = dict(
        **common,
        maxHoldingSessions=BASIC["holdSessions"],
        scanCadence="AFTER_FILING_DAY",
        universe="DATED_ISSUER_UNIVERSE",
        signalSource="ORIGINAL_10Q_QUARTERLY_EPS",
    )
    items = [
        dict(
            strategyId="ALT-MOM-01",
            version="ALT-MOM-01.1.0.0",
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
        PEAD | dict(profile=pead),
        sec_yoy.REGISTRY | dict(profile=sec | dict(entryWindow="NEXT_SESSION_FIRST_MINUTE_SIP")),
        sec_yoy.BASIC_REGISTRY
        | dict(profile=sec | dict(entryWindow="NEXT_SESSION_OPEN_PLUS_17_MINUTES_IEX")),
        day_breakout.REGISTRY
        | dict(
            profile=day_breakout.REGISTRY["profile"] | dict(scanCadence="SCHEDULED_REGULAR_MINUTE")
        ),
        AGENT_DAY,
    ]
    return [s | dict(scheduledSelection=True) for s in items]


def discover(horizon: Horizon | None):
    items = [s for s in versions() if horizon is None or s["profile"]["holdingHorizon"] == horizon]
    return dict(
        items=items,
        nextCursor=None,
        requestedHorizon=horizon,
        discoveryStatus="AVAILABLE" if items else "NO_COMPATIBLE_STRATEGY",
    )
