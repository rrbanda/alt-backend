"""session_stats["consecutive_losses"]: the losing streak fed to the LIVE-only circuit
breaker (check_circuit_breaker). "losses" stays the displayed total.

Synthetic symbols and amounts only.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import orb_entry, orb_monitor
from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState
from app.orb_utilities import next_consecutive_losses, trailing_losing_streak

L, W, Z = Decimal("-25.00"), Decimal("40.00"), Decimal("0")


# ── pure streak math ─────────────────────────────────────────────────────────


def test_streak_l_l_w_l_is_one():
    assert trailing_losing_streak([(L, 10), (L, 10), (W, 10), (L, 10)]) == 1


def test_streak_rules():
    assert next_consecutive_losses(2, L, 10) == 3
    assert next_consecutive_losses(2, W, 10) == 0
    assert next_consecutive_losses(2, Z, 10) == 2     # 0-P&L close: unchanged
    assert next_consecutive_losses(2, L, 0) == 2      # 0-share close: unchanged
    assert trailing_losing_streak([(L, 10), (Z, 10), (L, 0), (L, 10)]) == 2
    assert trailing_losing_streak([]) == 0


# ── reconcile close path ─────────────────────────────────────────────────────


def _session() -> ORBSessionState:
    s = ORBSessionState(session_id="sid-1", session_date=date(2030, 1, 2))
    s.session_stats = {"losses": 0, "consecutive_losses": 0, "gross_pnl": 0}
    return s


async def _close(sess: ORBSessionState, exit_price: str, qty: int = 100) -> None:
    sess.active_positions["p1"] = ORBPosition(
        position_id="p1", symbol="QQQZ", state=ORBPositionState.EXITING, session_id="sid-1")

    async def acc(rows, pos_row, executor, sell_fills_by_type=None):
        if sell_fills_by_type is not None and qty:
            sell_fills_by_type["STOP"] = qty
        return (qty, Decimal("10.00") * qty, qty, Decimal(exit_price) * qty, True, False, None)

    pos_row = {"symbol": "QQQZ", "broker_order_id": "b-entry", "state": "EXITING",
               "stop_order_id": "b-stop", "planned_stop_price": "9.50"}
    with patch.object(orb_monitor, "_load_position_records",
                      AsyncMock(return_value=([], pos_row))), \
         patch.object(orb_monitor, "_adopt_bracket_legs", AsyncMock(return_value=False)), \
         patch.object(orb_monitor, "_accumulate_fill_data", acc), \
         patch.object(orb_monitor, "_process_position_close", AsyncMock(return_value=True)):
        await orb_monitor.reconcile_position("p1", AsyncMock(), session=sess)


@pytest.mark.asyncio
async def test_reconcile_tracks_streak_and_total():
    sess = _session()
    for price in ("9.50", "9.60", "10.40", "9.70"):   # L, L, W, L
        await _close(sess, price)
    assert sess.session_stats["consecutive_losses"] == 1
    assert sess.session_stats["losses"] == 3         # the displayed total is unchanged


@pytest.mark.asyncio
async def test_reconcile_flat_and_unfilled_closes_leave_streak():
    sess = _session()
    await _close(sess, "9.50")
    await _close(sess, "10.00")                      # 0-P&L
    await _close(sess, "0", qty=0)                   # entry never filled
    assert sess.session_stats["consecutive_losses"] == 1


# ── restore: closes counted in closed_at order ───────────────────────────────


def _mappings(rows):
    return MagicMock(mappings=MagicMock(return_value=MagicMock(all=MagicMock(return_value=rows))))


@pytest.mark.asyncio
async def test_restore_counts_trailing_streak_in_close_order():
    from app.orb_restore import _restore_session_state_from_db

    t0 = datetime(2030, 1, 2, 15, 0, tzinfo=UTC)

    def row(minutes: int, pnl: Decimal) -> dict:
        return {"state": "CLOSED", "realized_pnl_usd": pnl, "actual_quantity": 10,
                "sell_types": ["STOP"], "closed_at": t0 + timedelta(minutes=minutes)}

    # Returned out of order. Close order: L(1) L(2) W(3) L(4) L(5) → streak 2.
    stat_rows = [row(4, L), row(3, W), row(1, L), row(5, L), row(2, L),
                 {"state": "CANCELED", "realized_pnl_usd": None, "actual_quantity": 0,
                  "sell_types": [], "closed_at": None}]
    sess = ORBSessionState(session_id="sid", session_date=date(2030, 1, 2))
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_mappings([]), _mappings([]), _mappings(stat_rows)])
    db.scalar = AsyncMock(return_value=None)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    with patch("app.orb_restore._sessions", return_value=ctx):
        await _restore_session_state_from_db("sid", session=sess)
    assert sess.session_stats["consecutive_losses"] == 2
    assert sess.session_stats["losses"] == 4
    sql = str(db.execute.await_args_list[2].args[0])
    assert "ORDER BY p.closed_at" in sql


# ── the LIVE guard receives the streak ───────────────────────────────────────


@pytest.mark.asyncio
async def test_live_guard_receives_streak_not_total():
    sess = ORBSessionState(session_id="sid", session_date=date(2030, 1, 2))
    sess.session_stats = {"losses": 7, "consecutive_losses": 2}
    db = MagicMock()
    db.execute = AsyncMock(return_value=_mappings([]))
    db.scalar = AsyncMock(return_value=0)
    account = SimpleNamespace(equity=Decimal("50000"), cash=Decimal("50000"),
                              buying_power=Decimal("0"), daytrade_count=0)
    guards = MagicMock(return_value=None)
    alloc = SimpleNamespace(quantity=50, binding_constraint="risk")
    with patch.object(orb_entry, "_query_live_exposure",
                      AsyncMock(return_value=(Decimal("0"), Decimal("0"), Decimal("0")))), \
         patch.object(orb_entry.orb_portfolio, "allocate", return_value=alloc), \
         patch.object(orb_entry.settings, "TRADING_MODE", SimpleNamespace(value="LIVE")), \
         patch("app.services.live_trading_guards.run_all_live_guards", guards):
        out = await orb_entry._compute_entry_allocation(
            db=db, session_id="sid", sym="QQQZ", entry_limit=Decimal("20.00"),
            stop_ref=Decimal("19.00"), candidate={"symbol": "QQQZ", "or_volume": 1_000_000},
            account=account, trigger_price=Decimal("20.00"),
            trigger_time=datetime(2030, 1, 2, 15, 0, tzinfo=UTC), sess=sess,
        )
    assert out is not None
    assert guards.call_args.kwargs["consecutive_losses"] == 2
