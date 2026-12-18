"""RISK_DATA_STALE (unrealized refresh failing) must not block entries while flat.

With no open position, unrealized P&L is 0 by construction, so stale marks cannot hide a
loss. Realized P&L, the loss limit, the kill switch, halts and RISK_MONITOR_FAILING still
block. Synthetic symbols and amounts only.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import orb_risk, orb_signal
from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState


def _sess(*states: ORBPositionState) -> ORBSessionState:
    s = ORBSessionState(session_id="sid-f", session_date=date(2030, 1, 2))
    for i, st in enumerate(states):
        s.active_positions[f"p{i}"] = ORBPosition(
            position_id=f"p{i}", symbol=f"ZZ{i}", state=st, session_id="sid-f")
    return s


def _account() -> MagicMock:
    a = MagicMock(trading_blocked=False, account_blocked=False, pattern_day_trader=False,
                  daytrade_count=0, equity=Decimal("100000"))
    return a


async def _stale_tick(sess: ORBSessionState) -> None:
    sess.unrealized_fresh_at = datetime.now(UTC) - timedelta(seconds=300)
    with patch.object(orb_risk, "read_kill_switch", AsyncMock(return_value=orb_risk.KillSwitch())), \
         patch.object(orb_risk, "_refresh_unrealized", AsyncMock(side_effect=OSError())), \
         patch.object(orb_risk, "flatten_session", AsyncMock()), \
         patch("app.alerting.notify", AsyncMock()):
        await orb_risk.risk_tick(AsyncMock(), sess)
    assert "RISK_DATA_STALE" in sess.risk_degraded


async def _gate(sess: ORBSessionState, ks: orb_risk.KillSwitch | None = None) -> str | None:
    with patch.object(orb_risk, "is_macro_blackout_day", lambda _d: None), \
         patch.object(orb_risk, "read_kill_switch",
                      AsyncMock(return_value=ks or orb_risk.KillSwitch())):
        return await orb_risk.check_entry_allowed("ZZQ", _account(), sess)


@pytest.mark.asyncio
async def test_stale_marks_do_not_block_when_flat():
    sess = _sess(ORBPositionState.CLOSED, ORBPositionState.CANCELED)
    await _stale_tick(sess)
    assert await _gate(sess) is None


@pytest.mark.parametrize("state", [
    ORBPositionState.RESERVED, ORBPositionState.SUBMITTED, ORBPositionState.RECOVERING,
    ORBPositionState.PROTECTED, ORBPositionState.EXITING,
])
@pytest.mark.asyncio
async def test_stale_marks_block_with_any_open_position(state):
    sess = _sess(ORBPositionState.CLOSED, state)
    await _stale_tick(sess)
    assert await _gate(sess) == "RISK_DATA_STALE"


@pytest.mark.asyncio
async def test_monitor_failing_still_blocks_when_flat():
    sess = _sess()
    with patch("app.alerting.notify", AsyncMock()):
        await orb_risk._set_risk_degraded(sess, "RISK_DATA_STALE")
        await orb_risk._set_risk_degraded(sess, "RISK_MONITOR_FAILING")
    assert await _gate(sess) == "RISK_MONITOR_FAILING"


@pytest.mark.asyncio
async def test_kill_switch_still_blocks_when_flat_and_stale():
    sess = _sess()
    await _stale_tick(sess)
    assert await _gate(sess, orb_risk.KillSwitch(entries_halted=True)) == "KILL_SWITCH"


@pytest.mark.asyncio
async def test_realized_loss_limit_still_blocks_when_flat_and_stale(monkeypatch):
    sess = _sess(ORBPositionState.CLOSED)
    sess.realized_pnl = Decimal("-700")
    monkeypatch.setattr(orb_signal.settings, "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", "500")
    await _stale_tick(sess)                          # realized breach, no exposure
    assert sess.entries_halt_reason == "DAILY_LOSS_LIMIT_FLATTEN"
    assert await _gate(sess) == "DAILY_LOSS_LIMIT_FLATTEN"


def test_late_gate_excludes_only_the_entry_being_gated():
    sess = _sess(ORBPositionState.SUBMITTED)          # p0 = the entry being submitted
    sess.risk_degraded = {"RISK_DATA_STALE"}
    assert orb_risk.entry_blocking_degraded_reason(sess, entering_position_id="p0") == ""
    assert orb_risk.entry_blocking_degraded_reason(sess) == "RISK_DATA_STALE"
    sess.active_positions["p9"] = ORBPosition(
        position_id="p9", symbol="ZZ9", state=ORBPositionState.PROTECTED, session_id="sid-f")
    assert orb_risk.entry_blocking_degraded_reason(sess, entering_position_id="p0") == \
        "RISK_DATA_STALE"
