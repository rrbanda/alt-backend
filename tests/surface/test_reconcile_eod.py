"""Tests for reconcile_position guards, eod_liquidation, and ORBPositionState DB interop.

Unit tests only — no real DB or Alpaca API. Patches _session and _sessions.
"""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState, TERMINAL_STATES


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_session(positions: dict[str, ORBPosition] | None = None) -> ORBSessionState:
    from datetime import date
    s = ORBSessionState(session_id="sess-test", session_date=date(2026, 12, 4))
    if positions:
        s.active_positions.update(positions)
    return s


def _mock_sessions_ctx(rows=None, pos_row=None, cmd_rows=None):
    """Return a mock _sessions factory whose DB returns specified rows.

    db.execute must be AsyncMock (awaitable) but return a plain MagicMock
    so that .mappings().all() / .one_or_none() chain synchronously.
    """
    mock_result = MagicMock()
    mock_result.mappings.return_value.all.return_value = rows or []
    mock_result.mappings.return_value.one_or_none.return_value = pos_row
    mock_result.scalar.return_value = None

    mock_db = MagicMock()
    mock_db.execute = AsyncMock(return_value=mock_result)

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    mock_begin = MagicMock()
    mock_begin.__aenter__ = AsyncMock(return_value=mock_db)
    mock_begin.__aexit__ = AsyncMock(return_value=False)

    mock_factory = MagicMock(return_value=mock_ctx)
    mock_factory.begin = MagicMock(return_value=mock_begin)
    return mock_factory


# ---------------------------------------------------------------------------
# reconcile_position guard tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_no_db_row_returns_early():
    """reconcile_position is a no-op when the DB has no row for the position."""
    from app.orb_monitor import reconcile_position

    session = _make_session()
    mock_executor = AsyncMock()
    mock_sessions = _mock_sessions_ctx(cmd_rows=[], pos_row=None)

    with patch("app.orb_worker._session", session), \
         patch("app.orb_monitor._sessions", mock_sessions):
        await reconcile_position("nonexistent-pid", mock_executor)

    mock_executor.submit_stop.assert_not_called()
    mock_executor.submit_exit.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_eod_exit_attempted_flag_blocks_stop():
    """When eod_exit_attempted=True in _session, reconcile must NOT place a new stop."""
    from app.orb_monitor import reconcile_position

    pos = ORBPosition(
        position_id="p1",
        symbol="SPY",
        state=ORBPositionState.PROTECTED,
        broker_order_id="broker-123",
        stop_order_id="",
        eod_exit_attempted=True,
        actual_quantity=13,
    )
    session = _make_session({"p1": pos})
    mock_executor = AsyncMock()

    # DB row says remaining_shares > 0, all entries terminal, no active stop
    pos_row = {
        "symbol": "SPY",
        "state": "PROTECTED",
        "actual_quantity": 13,
        "actual_avg_entry": Decimal("738.00"),
        "actual_stop_price": None,
        "broker_order_id": "broker-123",
        "stop_order_id": "",
        "session_id": "sess-test",
        "planned_quantity": 13,
        "planned_entry_price": Decimal("738.00"),
        "planned_stop_price": Decimal("733.00"),
        "planned_risk_usd": Decimal("65.00"),
    }
    # One filled ENTRY command, no STOP command
    cmd_row = {
        "id": "cmd-entry",
        "command_type": "ENTRY",
        "payload": '{"broker_order_id": "broker-123"}',
        "terminal_state": None,
    }

    mock_sessions = _mock_sessions_ctx(rows=[cmd_row], pos_row=pos_row)

    # Executor returns filled entry order
    filled_state = MagicMock()
    filled_state.status = "filled"
    filled_state.filled_qty = 13
    filled_state.avg_price = Decimal("738.00")
    filled_state.planned_qty = 13
    mock_executor.get_order_state = AsyncMock(return_value=filled_state)

    with patch("app.orb_worker._session", session), \
         patch("app.orb_monitor._sessions", mock_sessions):
        await reconcile_position("p1", mock_executor)

    mock_executor.submit_stop.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_db_exiting_state_blocks_stop():
    """When DB state='EXITING', reconcile must NOT place a new stop (EOD ownership guard)."""
    from app.orb_monitor import reconcile_position

    # _session has no eod_exit_attempted but DB says EXITING
    pos = ORBPosition(
        position_id="p1",
        symbol="QQQ",
        state=ORBPositionState.EXITING,
        broker_order_id="broker-456",
        actual_quantity=14,
        eod_exit_attempted=False,
    )
    session = _make_session({"p1": pos})
    mock_executor = AsyncMock()

    pos_row = {
        "symbol": "QQQ",
        "state": "EXITING",  # DB says EXITING — reconcile must defer
        "actual_quantity": 14,
        "actual_avg_entry": Decimal("672.00"),
        "actual_stop_price": None,
        "broker_order_id": "broker-456",
        "stop_order_id": "",
        "session_id": "sess-test",
        "planned_quantity": 14,
        "planned_entry_price": Decimal("672.00"),
        "planned_stop_price": Decimal("663.00"),
        "planned_risk_usd": Decimal("126.00"),
    }
    cmd_row = {
        "id": "cmd-entry2",
        "command_type": "ENTRY",
        "payload": '{"broker_order_id": "broker-456"}',
        "terminal_state": None,
    }
    mock_sessions = _mock_sessions_ctx(rows=[cmd_row], pos_row=pos_row)

    filled_state = MagicMock()
    filled_state.status = "filled"
    filled_state.filled_qty = 14
    filled_state.avg_price = Decimal("672.00")
    filled_state.planned_qty = 14
    mock_executor.get_order_state = AsyncMock(return_value=filled_state)

    with patch("app.orb_worker._session", session), \
         patch("app.orb_monitor._sessions", mock_sessions):
        await reconcile_position("p1", mock_executor)

    mock_executor.submit_stop.assert_not_called()


# ---------------------------------------------------------------------------
# ORBPositionState DB interop
# ---------------------------------------------------------------------------


def test_all_states_round_trip_from_string():
    """Every ORBPositionState must reconstruct from its string value (DB row interop)."""
    for state in ORBPositionState:
        reconstructed = ORBPositionState(state.value)
        assert reconstructed == state, f"Round-trip failed for {state}"


def test_invalid_state_string_raises():
    """Typo 'PROTECTD' must raise ValueError — not silently wrong state."""
    with pytest.raises(ValueError):
        ORBPositionState("PROTECTD")


def test_terminal_states_correctness():
    """TERMINAL_STATES must match the set used in DB WHERE NOT IN clauses."""
    db_terminal = {"CLOSED", "CANCELED", "REJECTED"}
    assert {s.value for s in TERMINAL_STATES} == db_terminal


def test_is_terminal_non_terminal_states():
    non_terminal = [
        ORBPositionState.RESERVED,
        ORBPositionState.SUBMITTED,
        ORBPositionState.PROTECTED,
        ORBPositionState.RECOVERING,
        ORBPositionState.EXITING,
    ]
    for state in non_terminal:
        pos = ORBPosition(position_id="x", symbol="SPY", state=state)
        assert not pos.is_terminal(), f"{state} should not be terminal"


def test_is_terminal_terminal_states():
    for state in TERMINAL_STATES:
        pos = ORBPosition(position_id="x", symbol="SPY", state=state)
        assert pos.is_terminal(), f"{state} should be terminal"


def test_state_string_equality_for_db_comparison():
    """StrEnum must equal its string value — used in WHERE state NOT IN checks."""
    assert ORBPositionState.PROTECTED == "PROTECTED"
    assert "SUBMITTED" == ORBPositionState.SUBMITTED
    assert ORBPositionState("EXITING") == "EXITING"


# ---------------------------------------------------------------------------
# eod_liquidation basic guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eod_liquidation_no_rows_is_noop():
    """eod_liquidation with no open positions does nothing."""
    from app.orb_eod import eod_liquidation

    session = _make_session()
    mock_executor = AsyncMock()
    # DB returns no rows
    mock_sessions = _mock_sessions_ctx(rows=[])

    with patch("app.orb_worker._session", session), \
         patch("app.orb_eod._sessions", mock_sessions):
        await eod_liquidation("sess-abc", mock_executor)

    mock_executor.submit_exit.assert_not_called()
    mock_executor.cancel_order.assert_not_called()


# ---------------------------------------------------------------------------
# _check_and_move_breakeven — stop-to-breakeven logic
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_breakeven_not_triggered_below_1r():
    """_check_and_move_breakeven does not move stop when bid < entry + risk."""
    from app.orb_monitor import _check_and_move_breakeven

    pos_row = MagicMock()
    pos_row.__getitem__ = lambda self, k: {
        "symbol": "SPY", "actual_avg_entry": "500.00", "actual_stop_price": "495.00",
        "actual_quantity": 10, "stop_order_id": "stop-abc", "state": "PROTECTED",
    }[k]
    pos_row.state = ORBPositionState.PROTECTED

    mock_sessions = _mock_sessions_ctx(pos_row=pos_row)
    session = _make_session()
    mock_executor = AsyncMock()
    mock_executor.get_latest_quote = AsyncMock(return_value={"bp": "502.00"})  # below 505.00 (1R)

    with patch("app.orb_monitor._sessions", mock_sessions), \
         patch("app.orb_worker._session", session):
        await _check_and_move_breakeven("pos-123", mock_executor, session=session)

    mock_executor.cancel_order.assert_not_called()
    mock_executor.submit_stop.assert_not_called()


@pytest.mark.asyncio
async def test_breakeven_no_stop_order_id_skips():
    """_check_and_move_breakeven is a no-op when stop_order_id is None."""
    from app.orb_monitor import _check_and_move_breakeven

    pos_row = MagicMock()
    pos_row.__getitem__ = lambda self, k: {
        "symbol": "SPY", "actual_avg_entry": "500.00", "actual_stop_price": "495.00",
        "actual_quantity": 10, "stop_order_id": None, "state": "PROTECTED",
    }[k]
    pos_row.state = ORBPositionState.PROTECTED

    mock_sessions = _mock_sessions_ctx(pos_row=pos_row)
    session = _make_session()
    mock_executor = AsyncMock()

    with patch("app.orb_monitor._sessions", mock_sessions), \
         patch("app.orb_worker._session", session):
        await _check_and_move_breakeven("pos-123", mock_executor, session=session)

    mock_executor.get_latest_quote.assert_not_called()
    mock_executor.submit_stop.assert_not_called()


@pytest.mark.asyncio
async def test_breakeven_already_at_breakeven_skips():
    """_check_and_move_breakeven is a no-op when stop >= entry (already at breakeven)."""
    from app.orb_monitor import _check_and_move_breakeven

    pos_row = MagicMock()
    pos_row.__getitem__ = lambda self, k: {
        "symbol": "QQQ", "actual_avg_entry": "500.00", "actual_stop_price": "500.00",
        "actual_quantity": 5, "stop_order_id": "stop-xyz", "state": "PROTECTED",
    }[k]
    pos_row.state = ORBPositionState.PROTECTED

    mock_sessions = _mock_sessions_ctx(pos_row=pos_row)
    session = _make_session()
    mock_executor = AsyncMock()
    mock_executor.get_latest_quote = AsyncMock(return_value={"bp": "510.00"})

    with patch("app.orb_monitor._sessions", mock_sessions), \
         patch("app.orb_worker._session", session):
        await _check_and_move_breakeven("pos-456", mock_executor, session=session)

    mock_executor.cancel_order.assert_not_called()
    mock_executor.submit_stop.assert_not_called()


# ---------------------------------------------------------------------------
# _reconcile_broker_state — restart reconciliation (orb_restore)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_broker_state_skips_no_broker_id():
    """_reconcile_broker_state skips positions with no broker_order_id."""
    from app.orb_restore import _reconcile_broker_state

    rows = [{"id": "pos-1", "symbol": "SPY", "broker_order_id": None,
              "stop_order_id": None, "state": "SUBMITTED"}]
    mock_sessions = _mock_sessions_ctx(rows=rows)
    session = _make_session()
    mock_executor = AsyncMock()

    with patch("app.orb_restore._sessions", mock_sessions), \
         patch("app.orb_worker._session", session):
        await _reconcile_broker_state(mock_executor, "sess-abc", session=session)

    mock_executor.get_order_state_by_broker_id.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_broker_state_dispatches_handle_fill_on_filled():
    """_reconcile_broker_state calls handle_fill when entry order is filled."""
    from app.orb_restore import _reconcile_broker_state

    rows = [{"id": "pos-2", "symbol": "AAPL", "broker_order_id": "broker-111",
              "stop_order_id": None, "state": "SUBMITTED"}]
    mock_sessions = _mock_sessions_ctx(rows=rows)
    session = _make_session()

    mock_os = MagicMock()
    mock_os.status = "filled"
    mock_os.filled_qty = 10
    mock_os.avg_price = Decimal("150.00")

    mock_executor = AsyncMock()
    mock_executor.get_order_state_by_broker_id = AsyncMock(return_value=mock_os)

    with patch("app.orb_restore._sessions", mock_sessions), \
         patch("app.orb_restore.handle_fill", AsyncMock()) as mock_hf, \
         patch("app.orb_worker._session", session):
        await _reconcile_broker_state(mock_executor, "sess-abc", session=session)

    mock_hf.assert_called_once()
    call_args = mock_hf.call_args[0]
    assert call_args[0]["qty"] == "10"
    assert call_args[0]["price"] == "150.00"


@pytest.mark.asyncio
async def test_reconcile_broker_state_calls_terminal_on_canceled():
    """_reconcile_broker_state calls _handle_order_terminal for canceled orders."""
    from app.orb_restore import _reconcile_broker_state

    rows = [{"id": "pos-3", "symbol": "TSLA", "broker_order_id": "broker-222",
              "stop_order_id": None, "state": "SUBMITTED"}]
    mock_sessions = _mock_sessions_ctx(rows=rows)
    session = _make_session()

    mock_os = MagicMock()
    mock_os.status = "canceled"
    mock_os.filled_qty = 0
    mock_os.avg_price = None

    mock_executor = AsyncMock()
    mock_executor.get_order_state_by_broker_id = AsyncMock(return_value=mock_os)

    with patch("app.orb_restore._sessions", mock_sessions), \
         patch("app.orb_restore._handle_order_terminal", AsyncMock()) as mock_term, \
         patch("app.orb_worker._session", session):
        await _reconcile_broker_state(mock_executor, "sess-abc", session=session)

    mock_term.assert_called_once_with("broker-222", "canceled", mock_executor, session=session)
