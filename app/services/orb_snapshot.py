"""Shared canonical candidate snapshot identity and content digest.

Both the intelligence exporter (app/routers/intelligence_export.py) and
the ORB worker (app/orb_worker.py) must import this module to derive
identical snapshot IDs and content digests from committed DB data.

Snapshot ID input: session_id, frozen_at (from orb_sessions.frozen_at committed),
                   config_digest (from orb_sessions.config_digest)
Content digest input: complete candidate data from orb_opening_ranges
"""
from __future__ import annotations
import hashlib
import json
from datetime import datetime, timezone
from typing import Any


def _utc_iso(dt: datetime) -> str:
    """Normalize any datetime to UTC ISO 8601."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def candidate_snap_id(session_id: str, frozen_at: datetime, config_digest: str) -> str:
    """Canonical candidate snapshot ID from COMMITTED session data only.

    Uses orb_sessions.frozen_at (committed value) — never approximated with datetime.now().
    """
    payload = json.dumps(
        ["CANDIDATES", session_id, _utc_iso(frozen_at), config_digest],
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def candidate_content_digest(candidates: list[dict[str, Any]], session_id: str, config_digest: str) -> str:
    """Canonical content digest covering complete candidate payload."""
    canonical = sorted(
        [
            {
                "symbol": c.get("symbol", ""),
                "baseline_rank": c.get("baseline_rank") or c.get("rvol_rank"),
                "or_high": str(c.get("or_high", "")),
                "or_volume": c.get("or_volume"),
                "relative_volume": str(c.get("relative_volume") or c.get("rvol", "")),
                "atr": str(c.get("atr") or c.get("atr14", "")),
                "is_bullish": c.get("is_bullish"),
                "freeze_timestamp": str(c.get("freeze_timestamp") or c.get("finalized_at", "")),
            }
            for c in candidates
        ],
        key=lambda x: x["symbol"],
    )
    payload = json.dumps(
        {
            "candidates": canonical,
            "candidate_count": len(candidates),
            "config_digest": config_digest,
            "session_id": session_id,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()
