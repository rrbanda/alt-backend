"""Tests for ORBPositionState, ORBPosition, and ORBSessionState typed interfaces.

These tests verify that the type system correctly enforces the ORB position
state machine and that ORBPosition behaves correctly as a typed replacement
for the previous dict[str, dict] pattern.
"""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.execution.intents import (
    TERMINAL_STATES,
    ORBPosition,
    ORBPositionState,
    ORBSessionState,
)


# ---------------------------------------------------------------------------
# ORBPositionState
# ---------------------------------------------------------------------------


def test_state_enum_values_match_db_strings():
    """ORBPositionState values must match the DB CHECK constraint strings."""
    expected = {"RESERVED", "SUBMITTED", "PROTECTED", "RECOVERING", "EXITING", "CLOSED", "CANCELED", "REJECTED"}
    actual = {s.value for s in ORBPositionState}
    assert actual == expected


def test_terminal_states_are_correct():
    assert TERMINAL_STATES == {
        ORBPositionState.CLOSED,
        ORBPositionState.CANCELED,
        ORBPositionState.REJECTED,
    }


def test_state_compares_equal_to_string():
    """StrEnum must compare equal to its string value for DB row interop."""
    assert ORBPositionState.PROTECTED == "PROTECTED"
    assert ORBPositionState.SUBMITTED == "SUBMITTED"


def test_state_constructed_from_string():
    """Must be constructable from a raw DB string — used in F9 session restore."""
    state = ORBPositionState("PROTECTED")
    assert state == ORBPositionState.PROTECTED


def test_state_invalid_string_raises():
    with pytest.raises(ValueError):
        ORBPositionState("PROTECTD")  # typo — should be a ValueError, not silent wrong state


# ---------------------------------------------------------------------------
# ORBPosition
# ---------------------------------------------------------------------------


def test_position_defaults():
    pos = ORBPosition(
        position_id="abc123",
        symbol="SPY",
        state=ORBPositionState.SUBMITTED,
    )
    assert pos.broker_order_id == ""
    assert pos.stop_order_id == ""
    assert pos.actual_quantity == 0
    assert pos.eod_exit_attempted is False
    assert pos.recovering_since is None


def test_position_is_terminal_non_terminal():
    pos = ORBPosition(position_id="x", symbol="SPY", state=ORBPositionState.PROTECTED)
    assert not pos.is_terminal()


@pytest.mark.parametrize("state", [
    ORBPositionState.CLOSED,
    ORBPositionState.CANCELED,
    ORBPositionState.REJECTED,
])
def test_position_is_terminal_terminal_states(state):
    pos = ORBPosition(position_id="x", symbol="SPY", state=state)
    assert pos.is_terminal()


def test_transition_clears_recovering_since():
    """When leaving RECOVERING state, recovering_since must be cleared."""
    pos = ORBPosition(position_id="x", symbol="SPY", state=ORBPositionState.RECOVERING)
    pos.recovering_since = datetime.now(UTC)
    assert pos.recovering_since is not None

    pos.transition(ORBPositionState.PROTECTED)
    assert pos.state == ORBPositionState.PROTECTED
    assert pos.recovering_since is None, "recovering_since must be cleared on PROTECTED transition"


def test_transition_keeps_recovering_since_when_staying_recovering():
    """remaining in RECOVERING should not clear recovering_since."""
    pos = ORBPosition(position_id="x", symbol="SPY", state=ORBPositionState.RECOVERING)
    ts = datetime.now(UTC)
    pos.recovering_since = ts

    pos.transition(ORBPositionState.RECOVERING)
    assert pos.recovering_since == ts  # preserved


def test_transition_updates_state():
    pos = ORBPosition(position_id="x", symbol="SPY", state=ORBPositionState.SUBMITTED)
    pos.transition(ORBPositionState.PROTECTED)
    assert pos.state == ORBPositionState.PROTECTED


def test_position_attribute_mutation():
    """ORBPosition is mutable — broker IDs must be settable post-construction."""
    pos = ORBPosition(position_id="x", symbol="SPY", state=ORBPositionState.SUBMITTED)
    pos.broker_order_id = "broker-abc"
    pos.stop_order_id = "stop-def"
    pos.actual_quantity = 13
    pos.eod_exit_attempted = True

    assert pos.broker_order_id == "broker-abc"
    assert pos.stop_order_id == "stop-def"
    assert pos.actual_quantity == 13
    assert pos.eod_exit_attempted is True


# ---------------------------------------------------------------------------
# ORBSessionState
# ---------------------------------------------------------------------------


def test_session_state_defaults():
    from datetime import date
    state = ORBSessionState(session_id="sess-abc", session_date=date(2026, 12, 4))
    assert state.active_positions == {}
    assert state.session_entries == set()
    assert state.new_entries_open is True
    assert state.realized_pnl == Decimal("0")
    assert state.candidates == []


def test_session_state_reset():
    from datetime import date
    state = ORBSessionState(session_id="sess-abc", session_date=date(2026, 12, 4))
    pos = ORBPosition(position_id="p1", symbol="SPY", state=ORBPositionState.PROTECTED)
    state.active_positions["p1"] = pos
    state.session_entries.add("SPY")
    state.realized_pnl = Decimal("42.00")
    state.new_entries_open = False

    state.reset()

    assert state.active_positions == {}
    assert state.session_entries == set()
    assert state.realized_pnl == Decimal("0")
    assert state.new_entries_open is True


def test_session_state_active_positions_typed():
    """active_positions should contain ORBPosition objects with typed attributes."""
    from datetime import date
    state = ORBSessionState(session_id="sess-abc", session_date=date(2026, 12, 4))
    pos = ORBPosition(
        position_id="p1",
        symbol="QQQ",
        state=ORBPositionState.PROTECTED,
        stop_order_id="stop-123",
        actual_quantity=14,
    )
    state.active_positions["p1"] = pos

    retrieved = state.active_positions["p1"]
    assert retrieved.state == ORBPositionState.PROTECTED
    assert retrieved.stop_order_id == "stop-123"
    assert retrieved.actual_quantity == 14
    assert not retrieved.is_terminal()


# ---------------------------------------------------------------------------
# BreakoutCallback — closure-replacement dataclass for _on_breakout
# ---------------------------------------------------------------------------

def test_breakout_callback_starts_unfinalized():
    """BreakoutCallback starts with finalized_at=None."""
    from app.execution.intents import BreakoutCallback, ORBSessionState
    from datetime import date
    sess = ORBSessionState(session_id="test", session_date=date.today())
    cb = BreakoutCallback(session=sess, executor=None,
                          session_close=__import__('datetime').datetime.now(__import__('datetime').timezone.utc))
    assert not cb.is_finalized()
    assert cb.finalized_at is None


def test_breakout_callback_set_finalized():
    """set_finalized() makes is_finalized() True and finalized_at non-None."""
    from app.execution.intents import BreakoutCallback, ORBSessionState
    from datetime import date, datetime, timezone
    sess = ORBSessionState(session_id="test", session_date=date.today())
    cb = BreakoutCallback(session=sess, executor=None,
                          session_close=datetime.now(timezone.utc))
    dt = datetime.now(timezone.utc)
    cb.set_finalized(dt)
    assert cb.is_finalized()
    assert cb.finalized_at == dt


def test_breakout_callback_ref_cell_shared():
    """finalized_at_ref is a shared mutable ref — two references see the same value."""
    from app.execution.intents import BreakoutCallback, ORBSessionState
    from datetime import date, datetime, timezone
    sess = ORBSessionState(session_id="test", session_date=date.today())
    ref: list = [None]
    cb = BreakoutCallback(session=sess, executor=None,
                          session_close=datetime.now(timezone.utc),
                          finalized_at_ref=ref)
    assert not cb.is_finalized()
    # External mutation of the same list is visible inside the callback
    ref[0] = datetime.now(timezone.utc)
    assert cb.is_finalized()
