"""Tests for OTO entry submission (entry + stop_loss leg) in alpaca.py and intents.py.

ALT-ORB-01 has no profit target (RULE_MANIFEST["exit_rule"] == "stop_or_eod").
Verifies that:
1. BuyIntent carries stop_price and has NO take-profit field
2. submit_entry sends order_class=oto with stop_loss only — never take_profit
3. SubmittedOrder carries stop_broker_id (target_broker_id stays for legacy legs)
4. StopIntent and TargetIntent carry oca_group
"""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.execution.intents import BuyIntent, StopIntent, SubmittedOrder, TargetIntent


# ---------------------------------------------------------------------------
# Intent dataclass tests
# ---------------------------------------------------------------------------


def test_buy_intent_defaults():
    intent = BuyIntent(
        symbol="SPY",
        quantity=10,
        limit_price=Decimal("738.00"),
        client_order_id="abc123",
    )
    assert intent.order_type == "limit"
    assert intent.stop_price is None
    assert not hasattr(intent, "take_profit_price")


def test_buy_intent_rejects_take_profit():
    with pytest.raises(TypeError):
        BuyIntent(  # type: ignore[call-arg]
            symbol="SPY", quantity=10, limit_price=Decimal("738.00"),
            client_order_id="abc123", stop_price=Decimal("733.00"),
            take_profit_price=Decimal("748.00"),
        )


def test_buy_intent_with_stop():
    intent = BuyIntent(
        symbol="SPY",
        quantity=10,
        limit_price=Decimal("738.00"),
        client_order_id="abc123",
        order_type="limit",
        stop_price=Decimal("733.00"),
    )
    assert intent.stop_price == Decimal("733.00")


def test_buy_intent_market_order():
    intent = BuyIntent(
        symbol="SPY",
        quantity=10,
        limit_price=Decimal("0"),
        client_order_id="abc123",
        order_type="market",
        stop_price=Decimal("733.00"),
    )
    assert intent.order_type == "market"


def test_submitted_order_defaults():
    order = SubmittedOrder(
        broker_order_id="broker-123",
        client_order_id="client-456",
        status="new",
    )
    assert order.stop_broker_id == ""
    assert order.target_broker_id == ""


def test_submitted_order_bracket_legs():
    order = SubmittedOrder(
        broker_order_id="parent-123",
        client_order_id="client-456",
        status="accepted",
        stop_broker_id="stop-789",
        target_broker_id="target-abc",
    )
    assert order.stop_broker_id == "stop-789"
    assert order.target_broker_id == "target-abc"


def test_stop_intent_oca_group():
    intent = StopIntent(
        symbol="SPY",
        quantity=10,
        stop_price=Decimal("733.00"),
        client_order_id="stop-123",
        oca_group="SPY-group-1",
    )
    assert intent.oca_group == "SPY-group-1"


def test_target_intent_oca_group():
    intent = TargetIntent(
        symbol="SPY",
        quantity=10,
        limit_price=Decimal("748.00"),
        client_order_id="target-123",
        oca_group="SPY-group-1",
    )
    assert intent.oca_group == "SPY-group-1"


# ---------------------------------------------------------------------------
# AlpacaExecutor.submit_entry bracket path
# ---------------------------------------------------------------------------

_OTO_RESPONSE = {
    "id": "parent-order-id",
    "client_order_id": "client-123",
    "status": "accepted",
    "order_class": "oto",
    "legs": [
        {"id": "stop-leg-id", "type": "stop", "side": "sell"},
    ],
}

_LIMIT_RESPONSE = {
    "id": "simple-order-id",
    "client_order_id": "client-456",
    "status": "new",
}


def _mock_executor_with_response(response_body: dict) -> tuple:
    """Create an AlpacaExecutor with its httpx client replaced by an AsyncMock.

    httpx responses are synchronous objects — use MagicMock for them so that
    r.json() and r.raise_for_status() are plain sync calls, not coroutines.
    Only the HTTP method calls (.post, .get) need to be async.
    """
    from app.execution.alpaca import AlpacaExecutor

    mock_response = MagicMock()   # sync: .status_code, .json(), .raise_for_status()
    mock_response.status_code = 200
    mock_response.json.return_value = response_body

    mock_client = MagicMock()     # client itself is sync-managed
    mock_client.post = AsyncMock(return_value=mock_response)
    mock_client.get = AsyncMock(return_value=mock_response)

    executor = AlpacaExecutor()
    executor._client = mock_client
    return executor, mock_client


@pytest.mark.asyncio
async def test_submit_entry_oto_extracts_stop_leg_id():
    """submit_entry for an OTO order returns stop_broker_id; no target leg exists."""
    intent = BuyIntent(
        symbol="SPY",
        quantity=13,
        limit_price=Decimal("738.00"),
        client_order_id="client-123",
        stop_price=Decimal("733.00"),
    )
    executor, _ = _mock_executor_with_response(_OTO_RESPONSE)
    result = await executor.submit_entry(intent)

    assert result.broker_order_id == "parent-order-id"
    assert result.stop_broker_id == "stop-leg-id"
    assert result.target_broker_id == ""
    assert result.status == "accepted"


@pytest.mark.asyncio
async def test_submit_entry_limit_no_legs():
    """submit_entry for a simple limit order has empty leg IDs."""
    intent = BuyIntent(
        symbol="SPY",
        quantity=13,
        limit_price=Decimal("738.00"),
        client_order_id="client-456",
    )
    executor, _ = _mock_executor_with_response(_LIMIT_RESPONSE)
    result = await executor.submit_entry(intent)

    assert result.broker_order_id == "simple-order-id"
    assert result.stop_broker_id == ""
    assert result.target_broker_id == ""


@pytest.mark.asyncio
async def test_submit_entry_oto_body_has_stop_loss_and_no_take_profit():
    """submit_entry sends order_class=oto with stop_loss only — never take_profit."""
    intent = BuyIntent(
        symbol="QQQ",
        quantity=14,
        limit_price=Decimal("672.96"),
        client_order_id="client-789",
        stop_price=Decimal("663.45"),
    )
    response = {
        "id": "b1", "client_order_id": "client-789", "status": "accepted",
        "legs": [{"id": "s1", "type": "stop", "side": "sell"}],
    }
    executor, mock_client = _mock_executor_with_response(response)
    await executor.submit_entry(intent)

    call_kwargs = mock_client.post.call_args
    body = call_kwargs.kwargs.get("json", {}) or call_kwargs[1].get("json", {})
    assert body == {
        "symbol": "QQQ", "qty": "14", "side": "buy", "type": "limit",
        "time_in_force": "day", "client_order_id": "client-789",
        "limit_price": "672.96", "order_class": "oto",
        "stop_loss": {"stop_price": "663.45"},
    }


@pytest.mark.asyncio
async def test_submit_bracket_fetches_legs_when_missing_from_response():
    """When an OTO order fills immediately the POST response may omit the legs array.
    _submit_bracket_with_recovery must call get_order_state_by_broker_id to recover the
    stop leg so that the STOP command is inserted and reconcile skips re-placement."""
    from datetime import date
    from unittest.mock import patch

    from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState

    # POST response has no legs — simulates an immediate-fill bracket response
    no_legs_response = {
        "id": "parent-xyz",
        "client_order_id": "pos-abc",
        "status": "filled",
        # no "legs" key
    }
    # GET response (fallback) includes the bracket child leg IDs
    full_order_response = {
        "id": "parent-xyz",
        "client_order_id": "pos-abc",
        "status": "filled",
        "legs": [
            {"id": "stop-leg-xyz", "type": "stop", "side": "sell"},
        ],
    }

    post_resp = MagicMock()
    post_resp.status_code = 200
    post_resp.json.return_value = no_legs_response

    get_resp = MagicMock()
    get_resp.status_code = 200
    get_resp.json.return_value = full_order_response

    from app.execution.alpaca import AlpacaExecutor
    executor = AlpacaExecutor()
    mock_client = MagicMock()
    mock_client.post = AsyncMock(return_value=post_resp)
    mock_client.get = AsyncMock(return_value=get_resp)
    executor._client = mock_client

    sess = ORBSessionState(session_id="sess-t", session_date=date(2026, 12, 9))
    sess.active_positions["pos-abc"] = ORBPosition(
        position_id="pos-abc", symbol="QQQ", state=ORBPositionState.RESERVED
    )

    recorded: dict = {}

    async def _fake_record(position_id, sym, broker_order_id, stop_broker_id, **kw):
        recorded["stop"] = stop_broker_id
        recorded["kwargs"] = kw

    from app.orb_entry import _submit_bracket_with_recovery
    with patch("app.orb_entry._record_bracket_submission", new=AsyncMock(side_effect=_fake_record)):
        await _submit_bracket_with_recovery(
            position_id="pos-abc",
            sym="QQQ",
            actual_qty=15,
            submitted_limit=Decimal("652.25"),
            order_type="limit",
            stop_ref=Decimal("646.54"),
            entry_limit=Decimal("651.12"),
            is_retest=True,
            executor=executor,
            sess=sess,
        )

    assert recorded["stop"] == "stop-leg-xyz", f"expected stop-leg-xyz, got {recorded.get('stop')}"
    assert "target_broker_id" not in recorded["kwargs"]
    assert "target_price" not in recorded["kwargs"]
    body = mock_client.post.call_args.kwargs["json"]
    assert body["order_class"] == "oto" and "take_profit" not in body


@pytest.mark.asyncio
async def test_submit_entry_market_order():
    """Market order for ETF floor submits type=market with an OTO stop leg."""
    intent = BuyIntent(
        symbol="SPY",
        quantity=13,
        limit_price=Decimal("0"),
        client_order_id="client-mkt",
        order_type="market",
        stop_price=Decimal("733.00"),
    )
    response = {
        "id": "mkt-1", "client_order_id": "client-mkt", "status": "accepted",
        "legs": [{"id": "ms1", "type": "stop", "side": "sell"}],
    }
    executor, mock_client = _mock_executor_with_response(response)
    result = await executor.submit_entry(intent)

    assert result.stop_broker_id == "ms1"
    assert result.target_broker_id == ""
    # Verify market type sent
    body = mock_client.post.call_args.kwargs.get("json", {})
    assert body.get("type") == "market"
    assert "limit_price" not in body
    assert body["order_class"] == "oto" and "take_profit" not in body
