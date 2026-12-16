"""Final universe attribution survives the full-universe swap, restart and export.

The premarket build writes orb_universe with ON CONFLICT DO NOTHING. A full-universe
selection that overlaps a premarket row used to leave source='scan' with the premarket
ATR / prior close; the final selection now upserts its own values, and the session's
universe_source is persisted in orb_sessions.session_stats for restore and export.
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from app.execution.intents import ORBSessionState
from app.orb_session import _insert_universe_rows, _persist_universe_source
from app.routers.intelligence_export import _session_universe_source


def _row(sym: str, **kw):
    return {"symbol": sym, "asset_id": f"id-{sym}", "atr14": Decimal("1.25"),
            "adv20": Decimal("2e8"), "prior_close": Decimal("42.10"), "rank": 3, **kw}


def _compiled(call) -> tuple[str, dict]:
    stmt, params = call.args
    return str(stmt.compile(dialect=postgresql.asyncpg.dialect())), params


async def test_premarket_insert_keeps_first_write():
    db = AsyncMock()
    await _insert_universe_rows(db, "sid", [_row("NVDA", from_scan=True)])
    sql, params = _compiled(db.execute.await_args)
    assert "DO NOTHING" in sql and "DO UPDATE" not in sql
    assert params["source"] == "scan"


async def test_final_selection_upserts_source_and_values_on_overlap():
    db = AsyncMock()
    item = _row("NVDA", from_scan=True, from_full_universe=True)  # overlap with premarket
    await _insert_universe_rows(db, "sid", [item], upsert=True)
    sql, params = _compiled(db.execute.await_args)
    assert "ON CONFLICT (session_id, symbol) DO UPDATE SET" in sql
    for col in ("atr14", "adv20", "prior_close", "rank", "source"):
        assert f"{col}=EXCLUDED.{col}" in sql
    assert params["source"] == "full_universe_rvol"
    assert params["atr14"] == "1.25" and params["prior_close"] == "42.10"
    assert params["rank"] == 3


async def test_universe_source_persisted_into_session_stats_jsonb():
    db = AsyncMock()
    await _persist_universe_source(db, "sid-9", "full_universe_rvol")
    sql, params = _compiled(db.execute.await_args)
    assert "jsonb_build_object('universe_source', CAST($1 AS TEXT))" in sql.replace(
        "CAST($1 AS text)", "CAST($1 AS TEXT)")
    assert "COALESCE(session_stats, '{}'::jsonb)" in sql
    assert params == {"sid": "sid-9", "src": "full_universe_rvol"}


def _mappings(rows):
    return MagicMock(mappings=MagicMock(return_value=MagicMock(all=MagicMock(return_value=rows))))


@pytest.mark.parametrize("stored,expected,in_stats", [
    ("full_universe_rvol", "full_universe_rvol", True),
    (None, "premarket", False),
    ("garbage", "premarket", False),
])
async def test_restore_reads_universe_source(stored, expected, in_stats):
    from app.orb_restore import _restore_session_state_from_db

    sess = ORBSessionState(session_id="sid", session_date=None)  # type: ignore[arg-type]
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_mappings([]), _mappings([]), _mappings([])])
    db.scalar = AsyncMock(return_value=stored)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    with patch("app.orb_restore._sessions", return_value=ctx):
        await _restore_session_state_from_db("sid", session=sess)
    assert sess.universe_source == expected
    assert ("universe_source" in sess.session_stats) is in_stats
    sqls = [str(c.args[0]) for c in db.scalar.await_args_list]
    assert any("session_stats->>'universe_source'" in sql for sql in sqls)


def test_export_universe_source_from_session_stats():
    assert _session_universe_source({"universe_source": "full_universe_rvol"}) == \
        "full_universe_rvol"
    assert _session_universe_source('{"universe_source": "full_universe_rvol"}') == \
        "full_universe_rvol"
    assert _session_universe_source(None) == "premarket"
    assert _session_universe_source({"attempted": 2}) == "premarket"
    assert _session_universe_source("not json") == "premarket"


async def test_export_universe_payload_attribution():
    from app.routers.intelligence_export import universe_snapshot

    sess_row = SimpleNamespace(id="sid", session="2026-12-16", strategy_version="v",
                               config_digest="d", feed="iex", scope="paper",
                               frozen_at=None,
                               session_stats={"universe_source": "full_universe_rvol"})
    u = SimpleNamespace(symbol="NVDA", asset_id="id", atr14=Decimal("1.25"),
                        adv20=Decimal("2e8"), prior_close=Decimal("42.10"), rank=1,
                        source="full_universe_rvol", created_at=None)
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MagicMock(fetchone=MagicMock(return_value=sess_row)),
        MagicMock(fetchall=MagicMock(return_value=[u])),
    ])
    out = await universe_snapshot(session_id="sid", db=db)
    assert out["payload"]["universe_source"] == "full_universe_rvol"
    assert out["payload"]["by_source"]["full_universe_rvol"] == 1
    assert out["payload"]["symbols"][0]["prior_close"] == "42.10"
