"""Safety regressions: bracket leg adoption, dead duplicate orders, oversold cover,
emergency-close holding re-checks, broker-rejected entries, and EOD bracket handling.

Unit tests only — no real DB or Alpaca API.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState, OrderState


def _submitted(pid: str) -> dict[str, ORBPosition]:
    return {pid: ORBPosition(position_id=pid, symbol="AAPL", state=ORBPositionState.SUBMITTED)}


def _session(positions: dict[str, ORBPosition] | None = None) -> ORBSessionState:
    s = ORBSessionState(session_id="sess-test", session_date=date(2026, 12, 7))
    if positions:
        s.active_positions.update(positions)
    return s


def _db_factory(rows=None, one=None):
    """Mock _sessions factory; returns the factory and the shared mock db for assertions."""
    result = MagicMock()
    result.mappings.return_value.all.return_value = rows or []
    result.mappings.return_value.one_or_none.return_value = one
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.scalar = AsyncMock(return_value=None)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=ctx)
    factory.begin = MagicMock(return_value=ctx)
    return factory, db


def _os(status="new", filled=0, stop_leg="", target_leg="", bid="parent-1") -> OrderState:
    return OrderState(
        broker_order_id=bid,
        client_order_id="cid",
        status=status,
        filled_qty=filled,
        avg_price=None,
        planned_qty=10,
        stop_leg_id=stop_leg,
        target_leg_id=target_leg,
    )


def _http_error(status: int, body: str = "rejected") -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://paper-api.alpaca.markets/v2/orders")
    return httpx.HTTPStatusError("err", request=req, response=httpx.Response(status, text=body))


# ── AlpacaExecutor: leg parsing and dead duplicate handling ────────────────────


def test_order_state_parses_bracket_legs():
    from app.execution.alpaca import AlpacaExecutor

    os = AlpacaExecutor._order_state_from_dict(
        {
            "id": "parent",
            "status": "new",
            "filled_qty": "0",
            "qty": "10",
            "legs": [
                {"id": "stop-leg", "type": "stop", "side": "sell"},
                {"id": "target-leg", "type": "limit", "side": "sell"},
            ],
        }
    )
    assert os.stop_leg_id == "stop-leg"
    assert os.target_leg_id == "target-leg"


def _executor_with(handler) -> object:
    from app.execution.alpaca import AlpacaExecutor

    ex = AlpacaExecutor()
    ex._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ex


@pytest.mark.asyncio
async def test_submit_stop_422_with_canceled_existing_order_raises():
    from app.execution.intents import StopIntent

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(422, json={"message": "client_order_id must be unique"})
        return httpx.Response(200, json={"id": "old", "status": "canceled"})

    ex = _executor_with(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await ex.submit_stop(  # type: ignore[attr-defined]
            StopIntent(symbol="AAPL", quantity=10, stop_price=Decimal("99"), client_order_id="c")
        )


@pytest.mark.asyncio
async def test_submit_stop_422_with_live_existing_order_is_idempotent():
    from app.execution.intents import StopIntent

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(422, json={"message": "client_order_id must be unique"})
        return httpx.Response(200, json={"id": "live", "status": "new"})

    ex = _executor_with(handler)
    res = await ex.submit_stop(  # type: ignore[attr-defined]
        StopIntent(symbol="AAPL", quantity=10, stop_price=Decimal("99"), client_order_id="c")
    )
    assert res.broker_order_id == "live"


@pytest.mark.asyncio
async def test_submit_entry_422_duplicate_returns_bracket_legs():
    from app.execution.intents import BuyIntent

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(422, json={"message": "client_order_id must be unique"})
        return httpx.Response(
            200,
            json={
                "id": "parent",
                "status": "new",
                "legs": [
                    {"id": "s1", "type": "stop", "side": "sell"},
                ],
            },
        )

    ex = _executor_with(handler)
    res = await ex.submit_entry(  # type: ignore[attr-defined]
        BuyIntent(
            symbol="AAPL", quantity=10, limit_price=Decimal("100"), client_order_id="pid",
            stop_price=Decimal("98"),
        )
    )
    assert (res.stop_broker_id, res.target_broker_id) == ("s1", "")


# ── Lost-ack bracket recovery ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_adopt_bracket_legs_records_legs_and_arms_ttl():
    from app.orb_monitor import _adopt_bracket_legs

    pid = "pos-1"
    sess = _session(_submitted(pid))
    executor = AsyncMock()
    executor.get_order_state.return_value = _os(stop_leg="stop-leg", target_leg="target-leg")
    factory, db = _db_factory()
    pos_row = {"symbol": "AAPL", "state": "RECOVERING", "planned_quantity": 10,
               "planned_stop_price": "98.00", "actual_stop_price": None}
    cmd_rows = [{"id": pid, "command_type": "ENTRY", "payload": "{}"}]

    with patch("app.orb_monitor._sessions", factory), \
         patch("app.orb_entry._cancel_if_unfilled", new=AsyncMock()) as ttl:
        adopted = await _adopt_bracket_legs(pid, cmd_rows, pos_row, executor, sess)
        import asyncio
        await asyncio.sleep(0)

    assert adopted is True
    sql = [str(c.args[0]) for c in db.execute.call_args_list]
    assert sum("INSERT INTO orb_commands" in s for s in sql) == 2
    params = [c.args[1] for c in db.execute.call_args_list]
    stop_cid = hashlib.sha256(f"stop:{pid}:10".encode()).hexdigest()[:32]
    stop_insert = next(p for p in params if p.get("id") == stop_cid)
    assert json.loads(stop_insert["payload"])["broker_order_id"] == "stop-leg"
    assert any(p.get("soid") == "stop-leg" for p in params)
    assert sess.active_positions[pid].stop_order_id == "stop-leg"
    ttl.assert_called_once()


@pytest.mark.asyncio
async def test_adopt_bracket_legs_skips_when_stop_already_recorded():
    from app.orb_monitor import _adopt_bracket_legs

    executor = AsyncMock()
    cmd_rows = [
        {"id": "pos-1", "command_type": "ENTRY", "payload": "{}"},
        {"id": "s", "command_type": "STOP", "payload": "{}"},
    ]
    adopted = await _adopt_bracket_legs(
        "pos-1", cmd_rows, {"symbol": "AAPL", "state": "RECOVERING"}, executor, _session()
    )
    assert adopted is False
    executor.get_order_state.assert_not_called()


@pytest.mark.asyncio
async def test_adopt_bracket_legs_ignores_non_bracket_entry():
    from app.orb_monitor import _adopt_bracket_legs

    executor = AsyncMock()
    executor.get_order_state.return_value = _os()
    cmd_rows = [{"id": "pos-1", "command_type": "ENTRY", "payload": "{}"}]
    adopted = await _adopt_bracket_legs(
        "pos-1", cmd_rows, {"symbol": "AAPL", "state": "SUBMITTED"}, executor, _session()
    )
    assert adopted is False


# ── Oversold / accidental short ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cover_oversold_buys_back_short_once():
    from app.orb_monitor import _cover_oversold

    sess = _session()
    executor = AsyncMock()
    executor.get_symbol_holding.return_value = -10
    executor.close_position.return_value = True

    await _cover_oversold("pos-1", "AAPL", 10, executor, sess)
    await _cover_oversold("pos-1", "AAPL", 10, executor, sess)

    executor.close_position.assert_called_once_with("AAPL")


@pytest.mark.asyncio
async def test_cover_oversold_noop_when_broker_not_short():
    from app.orb_monitor import _cover_oversold

    executor = AsyncMock()
    executor.get_symbol_holding.return_value = 0
    await _cover_oversold("pos-1", "AAPL", 5, executor, _session())
    executor.close_position.assert_not_called()


# ── Emergency close re-checks holdings ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_emergency_close_does_not_sell_when_position_went_flat():
    from app.orb_stops import _emergency_close

    executor = AsyncMock()
    executor.get_symbol_holding.return_value = None
    factory, _ = _db_factory()
    with patch("app.orb_stops._sessions", factory), \
         patch("app.orb_stops.asyncio.sleep", new=AsyncMock()), \
         patch("app.orb_stops.reconcile_position", new=AsyncMock()):
        await _emergency_close("pos-1", "AAPL", 10, executor, session=_session())
    executor.close_position.assert_not_called()


@pytest.mark.asyncio
async def test_emergency_close_uses_position_close_api():
    """Emergency close sends a sized sell under the EMERGENCY_EXIT row's client id, not
    DELETE /positions: the DELETE order had no client id, so its fills were never counted
    (overstating the position's remaining shares) and it sold unrelated shares of the
    symbol. Oversell is prevented by confirming stop/target cancels terminal and sizing at
    min(held, qty) from a holding re-check just before the sell; any short in a strategy
    symbol is covered by the intraday sweep (long-only strategy)."""
    from app.orb_stops import _emergency_close

    executor = AsyncMock()
    executor.get_symbol_holding.return_value = 10
    executor.get_order_state.return_value = None
    factory, _ = _db_factory()
    with patch("app.orb_stops._sessions", factory), \
         patch("app.orb_stops.asyncio.sleep", new=AsyncMock()), \
         patch("app.orb_stops.reconcile_position", new=AsyncMock()):
        await _emergency_close("pos-1", "AAPL", 10, executor, session=_session())
    executor.close_position.assert_not_called()
    intent = executor.submit_exit.await_args.args[0]
    assert intent.symbol == "AAPL" and intent.quantity == 10


@pytest.mark.asyncio
async def test_emergency_close_waits_longer_when_cancel_fails():
    """When bracket cancel throws, first sleep must be >= 5s to let the unfilled stop settle."""
    from app.orb_stops import _emergency_close

    executor = AsyncMock()
    executor.cancel_order.side_effect = RuntimeError("reject")
    executor.get_symbol_holding.return_value = 10
    factory, db = _db_factory()
    db.scalar = AsyncMock(return_value="stop-oid-abc")

    sleep_calls = []

    async def _capture_sleep(secs: float) -> None:
        sleep_calls.append(secs)

    with patch("app.orb_stops._sessions", factory), \
         patch("app.orb_stops.asyncio.sleep", new=_capture_sleep), \
         patch("app.orb_stops.reconcile_position", new=AsyncMock()):
        await _emergency_close("pos-1", "AAPL", 10, executor, session=_session())

    # The cancel is polled for confirmation first (1 s steps); because it never confirmed,
    # the first close attempt then waits >= 5 s for the unfilled stop to settle.
    polls = [x for x in sleep_calls[:8]]
    assert polls == [1] * 8, sleep_calls
    assert sleep_calls[8] >= 5, f"expected >=5s before the first close, got {sleep_calls[8]}"
    executor.submit_exit.assert_awaited()          # tracked, sized sell


# ── Stop client_order_id reuse ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_usable_stop_client_id_skips_canceled_order():
    from app.orb_stops import _usable_stop_client_id

    base = hashlib.sha256(b"stop:pos-1:10").hexdigest()[:32]
    executor = AsyncMock()
    executor.get_order_state.side_effect = (
        lambda cid: _os(status="canceled") if cid == base else None
    )

    cid = await _usable_stop_client_id("pos-1", 10, executor)
    assert cid == hashlib.sha256(b"stop:pos-1:10:1").hexdigest()[:32]


@pytest.mark.asyncio
async def test_usable_stop_client_id_reuses_live_order():
    from app.orb_stops import _usable_stop_client_id

    executor = AsyncMock()
    executor.get_order_state.return_value = _os(status="new")
    cid = await _usable_stop_client_id("pos-1", 10, executor)
    assert cid == hashlib.sha256(b"stop:pos-1:10").hexdigest()[:32]


# ── Broker-rejected entries ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_entry_403_without_order_is_rejected_and_released():
    from app.orb_entry import _entry_definitively_rejected

    pid = "pos-1"
    sess = _session(_submitted(pid))
    executor = AsyncMock()
    executor.get_order_state.return_value = None
    factory, db = _db_factory()
    with patch("app.orb_entry._sessions", factory):
        rejected = await _entry_definitively_rejected(
            pid, "AAPL", _http_error(403, "insufficient buying power"), executor, sess
        )
    assert rejected is True
    assert sess.active_positions[pid].state == ORBPositionState.REJECTED
    sql = " ".join(str(c.args[0]) for c in db.execute.call_args_list)
    assert "state='REJECTED'" in sql and "RELEASED" in sql
    cmd = [c for c in db.execute.call_args_list if "orb_commands" in str(c.args[0])]
    assert cmd and cmd[0].args[1]["ts"] == "REJECTED:INSUFFICIENT_BUYING_POWER"


@pytest.mark.asyncio
async def test_entry_403_with_existing_order_falls_back_to_recovery():
    from app.orb_entry import _entry_definitively_rejected

    executor = AsyncMock()
    executor.get_order_state.return_value = _os()
    assert not await _entry_definitively_rejected(
        "pos-1", "AAPL", _http_error(403), executor, _session()
    )


@pytest.mark.asyncio
async def test_entry_timeout_is_not_treated_as_rejection():
    from app.orb_entry import _entry_definitively_rejected

    executor = AsyncMock()
    assert not await _entry_definitively_rejected(
        "pos-1", "AAPL", httpx.ReadTimeout("t"), executor, _session()
    )
    executor.get_order_state.assert_not_called()


# ── EOD bracket handling ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_eod_target_cancel_uses_broker_leg_id():
    from app.orb_monitor import _eod_cancel_target_order

    rows = [{"id": "generated-cid", "payload": json.dumps({"broker_order_id": "target-leg"})}]
    factory, _ = _db_factory(rows=rows)
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.return_value = _os(status="held", bid="target-leg")
    executor.cancel_order.return_value = True

    with patch("app.orb_monitor._sessions", factory):
        await _eod_cancel_target_order("pos-1", "AAPL", executor)

    executor.get_order_state.assert_not_called()
    executor.cancel_order.assert_called_once_with("target-leg")


@pytest.mark.asyncio
async def test_eod_cancels_working_bracket_parent_for_protected_row():
    from app.orb_eod import eod_liquidation

    rows = [{"id": "pos-1", "symbol": "AAPL", "state": "PROTECTED", "actual_quantity": 0,
             "planned_quantity": 10, "broker_order_id": "parent-1", "stop_order_id": "stop-leg"}]
    factory, _ = _db_factory(rows=rows)
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.return_value = _os(status="new")

    with patch("app.orb_eod._sessions", factory), \
         patch("app.orb_eod._eod_exit_one_position", new=AsyncMock()):
        await eod_liquidation("sess-test", executor, session=_session())

    executor.cancel_order.assert_called_once_with("parent-1")
