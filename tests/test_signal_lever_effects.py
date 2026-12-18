"""0080: a sizing rejection records which levers acted on it (orb_signals.lever_effects),
and the SIGNALS export carries it."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

from app.execution.intents import ORBSessionState

EFFECTS = [
    {"lever_id": "doubtful_sizing", "source": "alt-agi", "mode": "active", "applied": True,
     "qty_before": 2, "qty_after": 1, "factor": "0.5", "detail": "tier=doubtful"},
]


async def test_rejection_persists_lever_effects():
    from app import orb_persist_entry

    captured: dict[str, Any] = {}

    class _Tx:
        async def __aenter__(self):
            db = MagicMock()

            async def _exec(stmt, params=None):
                captured["sql"], captured["params"] = str(stmt), params
            db.execute = _exec
            return db

        async def __aexit__(self, *a):
            return False

    sess = ORBSessionState(session_id="sid", session_date=date(2030, 1, 3))
    cand = {"symbol": "AAAA", "or_high": Decimal("20")}
    now = datetime(2030, 1, 3, 15, 0, tzinfo=UTC)
    with patch.object(orb_persist_entry._sessions, "begin", return_value=_Tx()):
        await orb_persist_entry._persist_signal_rejection(
            "sid", cand, Decimal("20.1"), now, "BELOW_MIN_QUANTITY_AFTER_INTEL:1",
            session=sess, lever_effects=EFFECTS)
    assert "lever_effects" in captured["sql"] and "CAST(:lever_effects AS jsonb)" in captured["sql"]
    assert json.loads(captured["params"]["lever_effects"]) == EFFECTS
    with patch.object(orb_persist_entry._sessions, "begin", return_value=_Tx()):
        await orb_persist_entry._persist_signal_rejection(
            "sid", cand, Decimal("20.1"), now, "MAX_OPEN_POSITIONS", session=sess)
    assert json.loads(captured["params"]["lever_effects"]) == []


def _signals_db(has_column: bool, raw: Any):
    sess_row = MagicMock(id="sid", session=date(2030, 1, 3), strategy_version="ALT-ORB-01.1.0.0",
                         config_digest="d", feed="iex", scope="paper", frozen_at=None, session_stats={})
    sig = MagicMock(id="sig-1", symbol="AAAA", signal_type="BREAKOUT_LONG", or_high=Decimal("20"),
                    trigger_price=Decimal("20.1"), trigger_time=datetime(2030, 1, 3, 15, 0, tzinfo=UTC),
                    observed_at=None, bid=None, ask=None, spread=None, quantity=None,
                    decision="BELOW_MIN_QUANTITY_AFTER_INTEL:1", rejection_reason=None, created_at=None,
                    lever_effects=raw)
    seen: list[str] = []

    async def _execute(stmt: Any, params: Any = None) -> Any:
        sql = str(stmt)
        seen.append(sql)
        res = MagicMock()
        if "information_schema.columns" in sql:
            res.scalar.return_value = 1 if has_column else None
        elif "FROM orb_sessions" in sql:
            res.fetchone.return_value = sess_row
        elif "FROM orb_signals s" in sql:
            res.fetchall.return_value = [sig]
        else:
            res.fetchall.return_value = []
            res.fetchone.return_value = None
        return res

    db = MagicMock()
    db.execute = _execute
    return db, seen


async def test_signals_export_includes_lever_effects():
    from app.routers.intelligence_export import signals_snapshot

    for raw in (EFFECTS, json.dumps(EFFECTS)):
        db, _ = _signals_db(True, raw)
        out = await signals_snapshot(session_id="sid", db=db)
        assert out["payload"]["signals"][0]["lever_effects"] == EFFECTS
    db, seen = _signals_db(False, None)
    out = await signals_snapshot(session_id="sid", db=db)
    assert out["payload"]["signals"][0]["lever_effects"] == []
    assert not any("s.lever_effects" in s for s in seen)
