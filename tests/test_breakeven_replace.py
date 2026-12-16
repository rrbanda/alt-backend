"""Breakeven stop move must be an atomic broker-side replace.

Submitting a second full-quantity stop while the original stop holds every share
is rejected by Alpaca (insufficient available qty) — breakeven silently never
happened. The move now uses replace_stop; if it fails the original stays live.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.execution.intents import StopIntent
from app.execution.simulated import SimulatedExecutor
from app.orb_stops import _replace_stop_at_breakeven


class _FakeDB:
    def __init__(self):
        self.calls = []

    async def execute(self, *a, **k):
        self.calls.append(a)


def _sessions_factory(db):
    class _S:
        @asynccontextmanager
        async def begin(self):
            yield db
    return _S()


async def _open_stop(ex: SimulatedExecutor) -> str:
    r = await ex.submit_stop(StopIntent(symbol="NVDA", quantity=100,
                                        stop_price=Decimal("98.00"), client_order_id="stop-1"))
    return r.broker_order_id


@pytest.mark.asyncio
async def test_breakeven_replaces_existing_stop_in_place():
    ex = SimulatedExecutor()
    stop_oid = await _open_stop(ex)
    ex.get_symbol_holding = AsyncMock(return_value=100)  # type: ignore[method-assign]
    sess = SimpleNamespace(active_positions={"p1": SimpleNamespace(stop_order_id=stop_oid)})
    db = _FakeDB()
    with patch("app.orb_stops._sessions", _sessions_factory(db)):
        await _replace_stop_at_breakeven("p1", "NVDA", Decimal("100.25"), 100, stop_oid, ex, sess)

    assert ex.replaced_order_ids == [stop_oid]
    assert ex.deleted_order_ids == []                       # no cancel step
    stops = [s for s in ex.submissions if s.get("type") == "stop"]
    assert [s["stop_price"] for s in stops] == ["98.00", "100.25"]   # original + replacement only
    new_oid = sess.active_positions["p1"].stop_order_id
    assert new_oid != stop_oid and ex.broker_orders[new_oid]["stop_price"] == "100.25"
    assert ex.broker_orders[stop_oid]["status"] == "replaced"


@pytest.mark.asyncio
async def test_failed_replace_leaves_original_stop_live():
    ex = SimulatedExecutor()
    stop_oid = await _open_stop(ex)
    ex.get_symbol_holding = AsyncMock(return_value=100)  # type: ignore[method-assign]
    ex.replace_stop = AsyncMock(side_effect=RuntimeError("422 rejected"))  # type: ignore[method-assign]
    sess = SimpleNamespace(active_positions={"p1": SimpleNamespace(stop_order_id=stop_oid)})
    with patch("app.orb_stops._sessions", _sessions_factory(_FakeDB())):
        await _replace_stop_at_breakeven("p1", "NVDA", Decimal("100.25"), 100, stop_oid, ex, sess)

    assert ex.broker_orders[stop_oid]["status"] == "new"    # still protecting the position
    assert sess.active_positions["p1"].stop_order_id == stop_oid
    assert ex.deleted_order_ids == []
