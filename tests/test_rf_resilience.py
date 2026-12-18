"""One failing position never stops the others: the F9 restore of RESERVED rows and the
periodic RECOVERING watchdog isolate per-position failures. Synthetic data only."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app import orb_monitor, orb_restore
from app.execution.intents import ORBSessionState


def _sess() -> ORBSessionState:
    return ORBSessionState(session_id="s-2030-01-02", session_date=date(2030, 1, 2))


def _factory(rows: list[dict[str, Any]]) -> Any:
    result = MagicMock()
    result.mappings.return_value.all.return_value = rows
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)

    @asynccontextmanager
    async def _cm() -> Any:
        yield db

    return MagicMock(side_effect=lambda: _cm())


async def test_failing_reserved_row_does_not_abort_restart() -> None:
    rows = [{"id": "p1", "symbol": "AAAA", "state": "RESERVED", "broker_order_id": None},
            {"id": "p2", "symbol": "BBBB", "state": "RESERVED", "broker_order_id": None}]
    resolve = AsyncMock(side_effect=[RuntimeError("db blip"), None])
    with patch.object(orb_restore, "_sessions", _factory(rows)), \
         patch.object(orb_restore, "_resolve_reserved_after_restart", resolve):
        await orb_restore._reconcile_broker_state(MagicMock(), "s-2030-01-02", session=_sess())
    assert [c.args[1] for c in resolve.await_args_list] == ["AAAA", "BBBB"]


async def test_watchdog_failure_is_contained_per_position() -> None:
    sess = _sess()
    with patch.object(orb_monitor, "reconcile_position", AsyncMock()), \
         patch.object(orb_monitor, "_breakeven_tick", AsyncMock()), \
         patch.object(orb_monitor, "_recovering_watchdog",
                      AsyncMock(side_effect=RuntimeError("boom"))):
        await orb_monitor._reconcile_tick("p1", MagicMock(), sess)  # must not raise


async def test_failing_reserved_row_blocks_its_symbol() -> None:
    rows = [{"id": "p1", "symbol": "AAAA", "state": "RESERVED", "broker_order_id": None}]
    sess = _sess()
    with patch.object(orb_restore, "_sessions", _factory(rows)), \
         patch.object(orb_restore, "_resolve_reserved_after_restart",
                      AsyncMock(side_effect=RuntimeError("db blip"))):
        await orb_restore._reconcile_broker_state(MagicMock(), "s-2030-01-02", session=sess)
    assert "AAAA" in sess.session_entries  # fail closed: no second entry this session


async def _watchdog_with(leg_status: str | None, entry_error: bool = False) -> AsyncMock:
    from datetime import UTC, datetime, timedelta

    from app.execution.intents import ORBPosition, ORBPositionState, OrderState
    sess = _sess()
    pos = ORBPosition(position_id="p1", symbol="AAAA", state=ORBPositionState.RECOVERING)
    pos.recovering_since = datetime.now(UTC) - timedelta(minutes=5)
    sess.active_positions["p1"] = pos
    ex = MagicMock()
    if entry_error:
        ex.get_order_state = AsyncMock(side_effect=RuntimeError("429"))
    else:
        ex.get_order_state = AsyncMock(return_value=OrderState(
            "brk-e", "p1", "filled", 100, None, stop_leg_id="brk-s"))
    ex.get_order_state_by_broker_id = AsyncMock(return_value=None if leg_status is None else
                                                OrderState("brk-s", "", leg_status, 0, None))
    emergency = AsyncMock()
    with patch.object(orb_monitor, "_recovering_db_quantity", AsyncMock(return_value=100)), \
         patch("app.orb_stops._emergency_close", emergency):
        await orb_monitor._recovering_watchdog("p1", ex, sess)
        import asyncio
        await asyncio.sleep(0)
    return emergency


async def test_watchdog_defers_when_bracket_stop_leg_is_working() -> None:
    assert not (await _watchdog_with("new")).called


async def test_watchdog_escalates_when_leg_dead_or_lookup_fails() -> None:
    assert (await _watchdog_with("canceled")).called
    assert (await _watchdog_with(None)).called
    assert (await _watchdog_with("new", entry_error=True)).called
