"""Residual cleanup must cancel bracket (OTO/OCO) stop legs before the market EXIT.

Bracket legs carry broker-assigned client ids, so looking them up by our command id
returns nothing and the stop stays live — the EXIT is then rejected for over-selling,
or both fill and the account ends up short. Cleanup now resolves the position's
stop_order_id (and payload broker ids) through resolve_live_order_id first.
"""
from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from app.execution.intents import StopIntent
from app.execution.simulated import SimulatedExecutor
from app.orb_cleanup import _cancel_residual_stop_and_target

pytestmark = pytest.mark.asyncio


async def _leg(ex: SimulatedExecutor, cid: str, kind: str = "stop") -> str:
    """Register an order as a bracket leg would appear: broker-assigned client id."""
    r = await ex.submit_stop(StopIntent(symbol="NVDA", quantity=100,
                                        stop_price=Decimal("98.00"), client_order_id=cid))
    ex.broker_orders[r.broker_order_id]["type"] = kind
    return r.broker_order_id


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch("app.orb_cleanup.asyncio.sleep", AsyncMock()):
        yield


async def test_oto_stop_leg_cancelled_via_position_stop_order_id():
    ex = SimulatedExecutor()
    stop_bid = await _leg(ex, "alpaca-assigned-leg-1")
    # Our STOP command id is not the leg's client id → client-id lookup finds nothing
    cmds = [{"id": "our-stop-cmd", "command_type": "STOP", "payload": "{}"}]
    assert await ex.get_order_state("our-stop-cmd") is None

    await _cancel_residual_stop_and_target("NVDA", cmds, ex, stop_order_id=stop_bid)

    assert ex.deleted_order_ids == [stop_bid]
    assert ex.broker_orders[stop_bid]["status"] == "canceled"


async def test_stale_stop_id_follows_replace_chain_before_cancel():
    ex = SimulatedExecutor()
    original = await _leg(ex, "alpaca-assigned-leg-2")
    live = (await ex.replace_stop(original, Decimal("100.25"))).broker_order_id  # breakeven

    await _cancel_residual_stop_and_target("NVDA", [], ex, stop_order_id=original)

    assert ex.deleted_order_ids == [live]          # the replaced id is never cancelled
    assert ex.broker_orders[live]["status"] == "canceled"


async def test_target_leg_cancelled_via_payload_broker_order_id_and_deduped():
    ex = SimulatedExecutor()
    stop_bid = await _leg(ex, "leg-stop")
    target_bid = await _leg(ex, "leg-target", kind="limit")
    cmds = [
        {"id": "our-stop", "command_type": "STOP",
         "payload": json.dumps({"broker_order_id": stop_bid})},   # same as stop_order_id
        {"id": "our-target", "command_type": "TARGET",
         "payload": {"broker_id": target_bid}},                  # legacy key, dict payload
    ]
    await _cancel_residual_stop_and_target("NVDA", cmds, ex, stop_order_id=stop_bid)

    assert sorted(ex.deleted_order_ids) == sorted([stop_bid, target_bid])  # each once
    assert ex.broker_orders[target_bid]["status"] == "canceled"


async def test_client_id_fallback_and_terminal_orders_skipped():
    ex = SimulatedExecutor()
    own = await _leg(ex, "our-stop-cmd")                 # standalone stop: our client id
    filled = await _leg(ex, "leg-filled")
    ex.broker_orders[filled]["status"] = "filled"
    cmds = [{"id": "our-stop-cmd", "command_type": "STOP", "payload": None}]

    await _cancel_residual_stop_and_target("NVDA", cmds, ex, stop_order_id=filled)

    assert ex.deleted_order_ids == [own]                 # filled leg not touched
