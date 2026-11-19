"""Market data service stubs — WP07. Regime is UNKNOWN until Q2 resolved."""

from __future__ import annotations

from datetime import datetime, timezone


def get_clock() -> dict:
    return {
        "is_open": False,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "next_open_utc": None,
        "next_close_utc": None,
    }


def get_regime() -> dict:
    # UNKNOWN until Q2 (regime version) is recorded
    return {"regime": "UNKNOWN", "as_of_utc": None}


def get_quotes(instrument_ids: list[str]) -> list[dict]:
    return [
        {
            "instrument_id": iid,
            "bid": None,
            "ask": None,
            "last": None,
            "as_of_utc": datetime.now(timezone.utc).isoformat(),
            "stale": True,  # stale=True when no live provider (Q5)
        }
        for iid in instrument_ids
    ]
