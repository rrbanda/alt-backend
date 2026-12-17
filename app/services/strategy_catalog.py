"""AR-001: discovery by intended holding horizon, independent of scan cadence.

ALT-ORB-01 is the only strategy. ALT-MOM-01 was removed on 2026-12-17 (see STRATEGIES.md).
"""

from typing import Literal

ORB = "ALT-ORB-01.1.0.0"  # Opening Range Breakout — intraday, multi-stock, env-authorized

# ALT-ORB-01 bracket profile — used in orb_positions.state machine only.
ORB_INTRADAY_BRACKET = "ALT_ORB_INTRADAY_BRACKET_V1"

Horizon = Literal["DAY", "WEEK", "MONTH"]


def versions():
    """Strategy choices exposed by /strategies."""
    return [
        dict(
            strategyId="ALT-ORB-01",
            version=ORB,
            scheduledSelection=False,  # continuous intraday; not an after-close scan
            name="ALT-ORB-01 · Opening range breakout",
            status="PAPER_ELIGIBLE",
            evidenceId=None,
            profile=dict(
                holdingHorizon="DAY",
                overnight=False,
                maxHoldingSessions=1,
                scanCadence="INTRADAY_CONTINUOUS_0930_TO_CLOSE",
                universe="ACTIVE_US_LISTED_COMMON_STOCKS_BY_ADV",
                signalSource="FIVE_MIN_OPENING_RANGE_BREAKOUT_RVOL",
                entryWindow="SAME_SESSION_09:35_TO_30MIN_BEFORE_CLOSE",
                exitPolicy="ATR_STOP_OR_EOD_LIQUIDATION",
            ),
        ),
    ]


def orb_registry() -> dict:
    """ALT-ORB-01 execution configuration."""
    from app.research import alt_orb as _alt_orb
    from app.research import orb_portfolio as _orb_portfolio

    return {
        "version": ORB,
        "bracket_profile": ORB_INTRADAY_BRACKET,
        "proof_mechanism": None,  # env-based authorization, no AAPL proof
        "scan_fn": _alt_orb.rank_candidates,
        "allocate_fn": _orb_portfolio.allocate,
        "opening_range_minutes": 5,
        "or_start_time": "09:30:00",  # ET
        "or_finalize_target": "09:35:30",  # ET (30s after OR ends)
        "or_finalize_deadline": "09:36:00",  # ET (REST recovery window)
        "entry_cutoff_min": 30,  # minutes before close
        "eod_liquidation_min": 15,  # minutes before close
        "universe_iex_max": 30,  # IEX WebSocket symbol limit
        "candidate_count": 20,  # top N by RVOL
    }


def discover(horizon: Horizon | None):
    items = [s for s in versions() if horizon is None or s["profile"]["holdingHorizon"] == horizon]
    return dict(
        items=items,
        nextCursor=None,
        requestedHorizon=horizon,
        discoveryStatus="AVAILABLE" if items else "NO_COMPATIBLE_STRATEGY",
    )
