"""The position-close UPDATE (orb_fills._process_position_close) against real PostgreSQL.

The characterization tests run it on a fake DB, which cannot catch parameter-type or
CASE/CAST errors. These run the real statement on a migrated database (TEST_DATABASE_URL;
skipped without it): a filled close books P&L and the realised risk, an entry that never
filled becomes CANCELED with no P&L, and a terminal row is never rewritten.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import orb_fills
from app.execution.intents import ORBPositionState

pytestmark = pytest.mark.asyncio


async def _seed(engine, state: str = "SUBMITTED") -> str:
    sid, pid = uuid.uuid4().hex, uuid.uuid4().hex
    async with engine.begin() as cx:
        await cx.execute(text(
            "INSERT INTO orb_sessions (id, session, strategy_version, config_digest, feed, scope)"
            " VALUES (:sid, DATE '2030-01-02', 'v', 'd', 'iex', 'paper')"), {"sid": sid})
        await cx.execute(text(
            "INSERT INTO orb_positions (id, session_id, scope, account_id, symbol, asset_id, state,"
            " planned_quantity, planned_entry_price, planned_stop_price, planned_risk_usd,"
            " strategy_version, config_digest)"
            " VALUES (:pid, :sid, 'paper', 'acct', 'ZZCL', 'asset', :state, 100, 20.00, 19.00,"
            " 100, 'v', 'd')"), {"pid": pid, "sid": sid, "state": state})
    return pid


async def _row(engine, pid: str) -> dict:
    async with engine.connect() as cx:
        r = await cx.execute(text(
            "SELECT state, actual_quantity, actual_avg_entry, realized_pnl_usd, actual_risk_usd"
            " FROM orb_positions WHERE id = :pid"), {"pid": pid})
        return dict(r.mappings().one())


class _Mem:
    def __init__(self) -> None:
        self.state = ORBPositionState.SUBMITTED

    def is_terminal(self) -> bool:
        return self.state in (ORBPositionState.CLOSED, ORBPositionState.CANCELED,
                              ORBPositionState.REJECTED)

    def transition(self, new: ORBPositionState) -> None:
        self.state = new


async def _close(engine, pid: str, qty: int, entry: str, pnl: str) -> tuple[bool, _Mem]:
    mem = _Mem()
    with patch.object(orb_fills, "_sessions", async_sessionmaker(engine, expire_on_commit=False)), \
         patch.object(orb_fills, "_cancel_residual_order", AsyncMock()), \
         patch.object(orb_fills, "_cancel_residual_target", AsyncMock()):
        first = await orb_fills._process_position_close(
            pid, "ZZCL", qty, Decimal(entry), Decimal(pnl), {"stop_order_id": None},
            {pid: mem}, AsyncMock())
    return first, mem


async def test_filled_close_books_pnl_and_realised_risk(engine) -> None:
    pid = await _seed(engine)
    first, mem = await _close(engine, pid, 60, "20.25", "45.00")
    row = await _row(engine, pid)
    assert first and mem.state == ORBPositionState.CLOSED
    assert row["state"] == "CLOSED" and row["actual_quantity"] == 60
    assert row["actual_avg_entry"] == Decimal("20.25")
    assert row["realized_pnl_usd"] == Decimal("45.00")
    # risk actually taken: (20.25 fill - 19.00 planned stop) x 60 filled, not the planned $100
    assert row["actual_risk_usd"] == Decimal("75.00")


async def test_unfilled_entry_is_canceled_without_pnl(engine) -> None:
    pid = await _seed(engine)
    first, mem = await _close(engine, pid, 0, "0", "0")
    row = await _row(engine, pid)
    assert first and mem.state == ORBPositionState.CANCELED
    assert row["state"] == "CANCELED" and row["actual_quantity"] == 0
    assert row["realized_pnl_usd"] is None and row["actual_risk_usd"] is None


@pytest.mark.parametrize("terminal", ["CANCELED", "REJECTED", "CLOSED"])
async def test_terminal_rows_are_never_rewritten(engine, terminal: str) -> None:
    pid = await _seed(engine, state=terminal)
    before = await _row(engine, pid)
    await _close(engine, pid, 60, "20.25", "45.00")
    assert await _row(engine, pid) == before
