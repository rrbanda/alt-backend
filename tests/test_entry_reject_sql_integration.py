"""The broker-rejection writes (orb_entry._entry_definitively_rejected) against real PostgreSQL.

The fake-DB tests cannot catch parameter-type errors (asyncpg cannot infer types inside
jsonb_build_object). This runs the real statements on a migrated database
(TEST_DATABASE_URL; skipped without it): the position becomes REJECTED, its reservation is
released, and the ENTRY command records the rejection reason and the broker's message.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import orb_entry

pytestmark = pytest.mark.asyncio


async def _seed(engine) -> str:
    sid, pid = uuid.uuid4().hex, uuid.uuid4().hex
    async with engine.begin() as cx:
        await cx.execute(text(
            "INSERT INTO orb_sessions (id, session, strategy_version, config_digest, feed, scope)"
            " VALUES (:sid, DATE '2030-01-02', 'v', 'd', 'iex', 'paper')"), {"sid": sid})
        await cx.execute(text(
            "INSERT INTO orb_positions (id, session_id, scope, account_id, symbol, asset_id, state,"
            " planned_quantity, planned_entry_price, planned_stop_price, planned_risk_usd,"
            " strategy_version, config_digest)"
            " VALUES (:pid, :sid, 'paper', 'acct', 'ZZRJ', 'asset', 'SUBMITTED', 10, 20.00, 19.00,"
            " 10, 'v', 'd')"), {"pid": pid, "sid": sid})
        await cx.execute(text(
            "INSERT INTO orb_reservations (id, session_id, scope, account_id, symbol,"
            " cash_hold_usd, risk_hold_usd, notional_usd, position_id, state)"
            " VALUES (:rid, :sid, 'paper', 'acct', 'ZZRJ', 200, 10, 200, :pid, 'ACTIVE')"),
            {"rid": uuid.uuid4().hex, "sid": sid, "pid": pid})
        await cx.execute(text(
            "INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)"
            " VALUES (:cid, :pid, 'ENTRY', '{\"qty\": 10}'::jsonb, now())"),
            {"cid": uuid.uuid4().hex, "pid": pid})
    return pid


def _http_error(status: int, message: str) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://paper.invalid/v2/orders")
    resp = httpx.Response(status, json={"message": message}, request=req)
    return httpx.HTTPStatusError(message, request=req, response=resp)


async def test_rejection_records_reason_on_entry_command(engine) -> None:
    pid = await _seed(engine)
    executor = AsyncMock()
    executor.get_order_state.return_value = None
    sess = MagicMock()
    sess.active_positions = {}
    sess.session_stats = {}
    with patch.object(orb_entry, "_sessions", async_sessionmaker(engine, expire_on_commit=False)):
        assert await orb_entry._entry_definitively_rejected(
            pid, "ZZRJ", _http_error(403, "insufficient buying power"), executor, sess)
    async with engine.connect() as cx:
        pos = (await cx.execute(text(
            "SELECT state, closed_at FROM orb_positions WHERE id=:pid"), {"pid": pid})).one()
        res = (await cx.execute(text(
            "SELECT state, released_at FROM orb_reservations WHERE position_id=:pid"),
            {"pid": pid})).one()
        cmd = (await cx.execute(text(
            "SELECT terminal_state, terminal_at, payload FROM orb_commands WHERE position_id=:pid"),
            {"pid": pid})).one()
    assert pos.state == "REJECTED" and pos.closed_at is not None
    assert res.state == "RELEASED" and res.released_at is not None
    assert cmd.terminal_state == "REJECTED:INSUFFICIENT_BUYING_POWER"
    assert cmd.terminal_at is not None
    assert cmd.payload["qty"] == 10
    assert cmd.payload["broker_rejection"]["status"] == 403
    assert "insufficient buying power" in cmd.payload["broker_rejection"]["body"]
