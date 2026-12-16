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


# ── Review findings: double counting, stale ids, tick rounding, rejection latch ──

from app.execution.intents import BuyIntent  # noqa: E402
from app.orb_fills import _accumulate_fill_data  # noqa: E402
from app.orb_stops import _BREAKEVEN_REJECTED, _stop_tick, resolve_live_order_id  # noqa: E402


@pytest.mark.asyncio
async def test_stop_fill_after_breakeven_is_counted_once():
    """Original STOP row follows replaced_by to the replacement, which also has its own
    BE row — the fill must be counted once (was sold=2N → oversold / premature CLOSED)."""
    ex = SimulatedExecutor()
    stop_oid = await _open_stop(ex)
    ex.get_symbol_holding = AsyncMock(return_value=100)  # type: ignore[method-assign]
    sess = SimpleNamespace(active_positions={"p1": SimpleNamespace(stop_order_id=stop_oid)})
    db = _FakeDB()
    with patch("app.orb_stops._sessions", _sessions_factory(db)):
        await _replace_stop_at_breakeven("p1", "NVDA", Decimal("100.25"), 100, stop_oid, ex, sess)
    new_oid = sess.active_positions["p1"].stop_order_id
    be_cid = ex.broker_orders[new_oid]["client_order_id"]
    ex.simulate_fill(be_cid, 60, Decimal("100.25"))           # partial stop fill

    rows = [
        # Alpaca assigns OTO leg client ids, so the original row resolves by broker id
        {"id": "unknown-leg-cid", "command_type": "STOP",
         "payload": {"broker_order_id": stop_oid}},
        {"id": be_cid, "command_type": "STOP", "payload": {"broker_order_id": new_oid}},
    ]
    pos_row = {"broker_order_id": None, "stop_order_id": new_oid}
    _, _, sold, _, _, has_active_stop, _ = await _accumulate_fill_data(rows, pos_row, ex)
    assert sold == 60
    assert has_active_stop is True                             # 40 shares still protected


@pytest.mark.asyncio
async def test_resolve_live_order_id_follows_replace_chain():
    ex = SimulatedExecutor()
    a = await _open_stop(ex)
    b = (await ex.replace_stop(a, Decimal("99"), client_order_id="b")).broker_order_id
    c = (await ex.replace_stop(b, Decimal("100"), client_order_id="c")).broker_order_id
    assert await resolve_live_order_id(ex, a) == c
    assert await resolve_live_order_id(ex, c) == c


@pytest.mark.asyncio
async def test_ambiguous_replace_repairs_stale_stop_id():
    """PATCH accepted but the response was lost: the stored id must be repaired to the
    replacement so EOD cancels the live stop (else the market exit is rejected)."""
    ex = SimulatedExecutor()
    stop_oid = await _open_stop(ex)
    ex.get_symbol_holding = AsyncMock(return_value=100)  # type: ignore[method-assign]
    real_replace = ex.replace_stop

    async def accepted_then_timeout(oid, price, client_order_id=None):
        await real_replace(oid, price, client_order_id=client_order_id)
        raise TimeoutError("response lost")

    ex.replace_stop = accepted_then_timeout  # type: ignore[method-assign]
    sess = SimpleNamespace(active_positions={"p1": SimpleNamespace(stop_order_id=stop_oid)})
    with patch("app.orb_stops._sessions", _sessions_factory(_FakeDB())):
        await _replace_stop_at_breakeven("p1", "NVDA", Decimal("100.25"), 100, stop_oid, ex, sess)
    live = sess.active_positions["p1"].stop_order_id
    assert live != stop_oid and ex.broker_orders[live]["status"] == "new"


@pytest.mark.asyncio
async def test_rejected_replace_is_not_retried_every_cycle():
    import httpx

    ex = SimulatedExecutor()
    stop_oid = await _open_stop(ex)
    ex.get_symbol_holding = AsyncMock(return_value=100)  # type: ignore[method-assign]
    req = httpx.Request("PATCH", "http://x")
    err = httpx.HTTPStatusError("422", request=req, response=httpx.Response(422, request=req))
    ex.replace_stop = AsyncMock(side_effect=err)  # type: ignore[method-assign]
    sess = SimpleNamespace(active_positions={"p9": SimpleNamespace(stop_order_id=stop_oid)})
    _BREAKEVEN_REJECTED.discard("p9")
    with patch("app.orb_stops._sessions", _sessions_factory(_FakeDB())):
        await _replace_stop_at_breakeven("p9", "NVDA", Decimal("100.25"), 100, stop_oid, ex, sess)
        await _replace_stop_at_breakeven("p9", "NVDA", Decimal("100.25"), 100, stop_oid, ex, sess)
    assert ex.replace_stop.await_count == 1
    assert ex.broker_orders[stop_oid]["status"] == "new"
    _BREAKEVEN_REJECTED.discard("p9")


@pytest.mark.parametrize("raw,expected", [
    ("100.2537", "100.26"),   # sub-penny avg fill → next cent up (still >= entry)
    ("100.25", "100.25"),
    ("0.51234", "0.5124"),    # sub-$1 → 4 decimals
])
def test_breakeven_stop_is_tick_rounded_up(raw, expected):
    assert str(_stop_tick(Decimal(raw))) == expected
