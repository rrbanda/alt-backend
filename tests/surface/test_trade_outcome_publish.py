"""TRADE_OUTCOME snapshot published to alt-agi after close.

alt-agi stores a snapshot's session_id/session_date columns from ``context``
(not ``payload``); session-scoped reads used by the post-close debrief filter on
them, so the worker must send both in context.
"""
from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.execution.intents import ORBSessionState

SESSION_DATE = date(2026, 12, 16)

_ROWS = [
    {
        "symbol": "NVDA",
        "realized_pnl_usd": 42.5,
        "actual_quantity": 10,
        "actual_avg_entry": 140.0,
        "actual_stop_price": 138.0,
        "sell_types": ["EXIT", "STOP"],
    },
]


def _sessions_ctx(rows):
    result = MagicMock()
    result.mappings.return_value.all.return_value = rows
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


def _http_client(status_code: int):
    resp = MagicMock(status_code=status_code, text="")
    client = MagicMock()
    client.post = AsyncMock(return_value=resp)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return client, MagicMock(return_value=ctx)


async def _publish(status_code: int = 201, rows=_ROWS):
    from app import orb_eod

    sess = ORBSessionState(session_id="sess-abc", session_date=SESSION_DATE)
    client, client_cls = _http_client(status_code)
    with patch.object(orb_eod.settings, "ALT_AGI_API_URL", "http://alt-agi:8090", create=True), \
         patch.object(orb_eod.settings, "ALT_AGI_API_TOKEN", "t", create=True), \
         patch("app.orb_eod._sessions", _sessions_ctx(rows)), \
         patch("httpx.AsyncClient", client_cls):
        await orb_eod._publish_trade_outcome(SESSION_DATE, sess)
    return client


@pytest.mark.asyncio
async def test_trade_outcome_context_carries_session_date_and_id():
    client = await _publish()
    client.post.assert_awaited_once()
    body = client.post.await_args.kwargs["json"]
    assert body["snapshot_type"] == "TRADE_OUTCOME"
    assert body["context"]["session_date"] == "2026-12-16"
    assert body["context"]["session_date"] == body["payload"]["session_date"]
    assert body["context"]["session_id"] == "sess-abc"
    assert body["context"]["source_type"] == "PAPER_ACTUAL"


@pytest.mark.asyncio
async def test_trade_outcome_id_is_deterministic_per_session_and_trades():
    first = (await _publish()).post.await_args.kwargs["json"]
    second = (await _publish()).post.await_args.kwargs["json"]
    assert first["snapshot_id"] == second["snapshot_id"]
    assert first["snapshot_id"].startswith("trade-outcome-2026-12-16-")

    changed = [dict(_ROWS[0], realized_pnl_usd=10.0)]
    third = (await _publish(rows=changed)).post.await_args.kwargs["json"]
    assert third["snapshot_id"] != first["snapshot_id"]


@pytest.mark.asyncio
async def test_trade_outcome_replay_409_is_non_fatal():
    # A replay of the same session's trades gets 409 (observed_at differs);
    # it must be treated as already published and never raise.
    client = await _publish(status_code=409)
    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_closed_trades_publishes_nothing():
    client = await _publish(rows=[])
    client.post.assert_not_awaited()


async def test_close_reason_comes_from_sell_commands():
    client = await _publish()
    trade = client.post.call_args.kwargs["json"]["payload"]["closed_trades"][0]
    assert trade["close_reason"] == "eod"


async def test_db_error_is_logged_at_error_not_swallowed(caplog):
    """2026-12-17: the query selected a non-existent close_reason column; the exception
    was logged at DEBUG and no TRADE_OUTCOME ever reached alt-agi."""
    from app import orb_eod

    sess = ORBSessionState(session_id="sess-abc", session_date=SESSION_DATE)
    broken = MagicMock()
    broken.__aenter__ = AsyncMock(side_effect=RuntimeError('column "close_reason" does not exist'))
    broken.__aexit__ = AsyncMock(return_value=False)
    err = MagicMock()
    with patch.object(orb_eod.settings, "ALT_AGI_API_URL", "http://alt-agi:8090", create=True), \
         patch("app.orb_eod._sessions", MagicMock(return_value=broken)), \
         patch.object(orb_eod.logger, "error", err):
        await orb_eod._publish_trade_outcome(SESSION_DATE, sess)
    assert err.called and "trade_outcome_publish_error" in err.call_args.args[0]


def test_publish_query_selects_only_existing_orb_positions_columns():
    """Regression: every p.<column> the publish query reads must exist in orb_positions
    (schema: migrations/versions/0066_orb_schema.py; no later migration adds columns)."""
    import inspect
    import re
    from pathlib import Path

    from app import orb_eod

    mig = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0066_orb_schema.py"
    block = mig.read_text().split('"orb_positions",', 1)[1].split("op.create_index", 1)[0]
    columns = set(re.findall(r'sa\.Column\("(\w+)"', block))
    assert {"symbol", "state", "actual_quantity", "realized_pnl_usd"} <= columns
    src = inspect.getsource(orb_eod._publish_trade_outcome)
    used = set(re.findall(r"\bp\.(\w+)", src))
    assert used and used <= columns, sorted(used - columns)
    assert "close_reason" not in columns
