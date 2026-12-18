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
