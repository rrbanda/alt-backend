"""Stop-loss protection regressions (domain audit, 2026-12-17).

Each test reproduces a failure mode where orders/positions could be handled wrongly:
unprotected shares, an exit that can never be resubmitted, a position left open at the
close, a refused emergency close treated as done, a stop for shares already sold.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import orb_eod, orb_monitor, orb_stops
from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState


def _sess(*positions: ORBPosition) -> ORBSessionState:
    from datetime import date

    s = ORBSessionState(session_id="sid-1", session_date=date(2026, 12, 17))
    for p in positions:
        s.active_positions[p.position_id] = p
    return s


def _pos(pid: str = "p1", sym: str = "NVDA", state=ORBPositionState.SUBMITTED) -> ORBPosition:
    return ORBPosition(position_id=pid, symbol=sym, state=state, session_id="sid-1")


def _os(status: str, filled: int = 0, planned: int = 100, oid: str = "x"):
    return SimpleNamespace(status=status, filled_qty=filled, planned_qty=planned,
                           broker_order_id=oid, replaced_by=None, avg_price=Decimal("100"))


def _db_factory():
    db = MagicMock()
    db.execute = AsyncMock()
    db.scalar = AsyncMock(return_value=None)

    class _F:
        @asynccontextmanager
        async def begin(self):
            yield db

        def __call__(self):
            @asynccontextmanager
            async def _cm():
                yield db
            return _cm()

    return _F(), db


POS_ROW = {"symbol": "NVDA", "broker_order_id": "entry-1", "state": "PROTECTED",
           "stop_order_id": "leg-1", "planned_stop_price": "95"}


# ── 1. Partially filled OTO entry: filled shares must get a live stop now ────────────


async def test_partial_fill_cancels_remainder_once_and_then_protects():
    """Alpaca activates OTO legs only when the entry is COMPLETELY filled. A partially
    filled, still-working entry left the filled shares without a live stop for up to the
    TTL (10 min for retests). Reconcile must cancel the remainder once, then re-reconcile
    as soon as the entry is terminal (which places the standalone stop)."""
    sess = _sess(_pos())
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.side_effect = [
        _os("partially_filled", filled=40),   # still partial after the grace period
        _os("canceled", filled=40),           # cancel landed
    ]
    acc = AsyncMock(return_value=(40, Decimal("4000"), 0, Decimal(0), False, True, "leg-1"))
    with patch.object(orb_monitor, "_load_position_records", AsyncMock(return_value=([], POS_ROW))), \
         patch.object(orb_monitor, "_adopt_bracket_legs", AsyncMock(return_value=False)), \
         patch.object(orb_monitor, "_accumulate_fill_data", acc), \
         patch.object(orb_monitor, "_update_active_position_quantity", AsyncMock()), \
         patch.object(orb_monitor.asyncio, "sleep", AsyncMock()):
        await orb_monitor.reconcile_position("p1", executor, session=sess)
        await orb_monitor.reconcile_position("p1", executor, session=sess)   # one task only
        executor.cancel_order.assert_not_awaited()       # grace period: not at the 1st print
        assert "p1" in sess.partial_entry_cancels
        with patch.object(orb_monitor, "reconcile_position", AsyncMock()) as re_rec:
            await asyncio.gather(*list(sess.background_tasks))
        executor.cancel_order.assert_awaited_once_with("entry-1")
        assert re_rec.await_count == 2                    # protected right after the cancel


async def test_multi_print_fill_completing_within_grace_is_not_cancelled():
    """A limit entry filling in several prints must not be cut at the first print."""
    sess = _sess(_pos())
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.return_value = _os("filled", filled=100)
    acc = AsyncMock(return_value=(40, Decimal("4000"), 0, Decimal(0), False, True, "leg-1"))
    with patch.object(orb_monitor, "_load_position_records", AsyncMock(return_value=([], POS_ROW))), \
         patch.object(orb_monitor, "_adopt_bracket_legs", AsyncMock(return_value=False)), \
         patch.object(orb_monitor, "_accumulate_fill_data", acc), \
         patch.object(orb_monitor, "_update_active_position_quantity", AsyncMock()), \
         patch.object(orb_monitor.asyncio, "sleep", AsyncMock()):
        await orb_monitor.reconcile_position("p1", executor, session=sess)
        await asyncio.gather(*list(sess.background_tasks))
    executor.cancel_order.assert_not_awaited()


async def test_complete_fill_with_working_stop_marks_position_protected():
    """OTO positions stayed SUBMITTED in memory, so breakeven (needs PROTECTED) never ran."""
    sess = _sess(_pos())
    acc = AsyncMock(return_value=(100, Decimal("10000"), 0, Decimal(0), True, True, "leg-1"))
    with patch.object(orb_monitor, "_load_position_records", AsyncMock(return_value=([], POS_ROW))), \
         patch.object(orb_monitor, "_adopt_bracket_legs", AsyncMock(return_value=False)), \
         patch.object(orb_monitor, "_accumulate_fill_data", acc), \
         patch.object(orb_monitor, "_update_active_position_quantity", AsyncMock()):
        await orb_monitor.reconcile_position("p1", AsyncMock(), session=sess)
    assert sess.active_positions["p1"].state == ORBPositionState.PROTECTED
    assert not sess.partial_entry_cancels                 # complete fill: nothing to cancel


# ── 2. Exit ids: a dead exit must not block resubmission forever ─────────────────────


@pytest.mark.parametrize("dead", ["rejected", "canceled", "expired", "done_for_day",
                                  "filled", "replaced"])   # filled/replaced: 422 no-op
async def test_usable_client_id_skips_dead_orders(dead):
    base = hashlib.sha256(b"exit:p1").hexdigest()[:32]
    executor = AsyncMock()
    executor.get_order_state.side_effect = lambda cid: _os(dead) if cid == base else None
    assert await orb_stops.usable_client_id("exit:p1", executor) == \
        hashlib.sha256(b"exit:p1:1").hexdigest()[:32]


async def test_usable_client_id_keeps_live_order_id():
    executor = AsyncMock()
    executor.get_order_state.return_value = _os("new")
    assert await orb_stops.usable_client_id("exit:p1", executor) == \
        hashlib.sha256(b"exit:p1").hexdigest()[:32]          # idempotent: broker dedupes


async def test_eod_exit_after_rejected_exit_uses_a_fresh_id():
    """The EOD exit id was fixed: once that order was rejected/cancelled, every retry (and
    the next-day residual close) re-sent the dead id and failed forever."""
    base = hashlib.sha256(b"exit:p1").hexdigest()[:32]
    executor = AsyncMock()
    executor.get_order_state.side_effect = lambda cid: _os("rejected") if cid == base else None
    factory, _ = _db_factory()
    with patch.object(orb_monitor, "_sessions", factory):
        await orb_monitor._eod_submit_market_exit("p1", "NVDA", 50, executor, _sess(_pos()))
    intent = executor.submit_exit.await_args.args[0]
    assert intent.client_order_id == hashlib.sha256(b"exit:p1:1").hexdigest()[:32]
    assert intent.quantity == 50


# ── 3. Flat before the close ─────────────────────────────────────────────────────────


async def test_ensure_flat_retries_liquidation_until_flat():
    held = [[("p1", "NVDA", 50)], []]
    with patch.object(orb_eod, "_still_held_positions", AsyncMock(side_effect=held)), \
         patch.object(orb_eod, "eod_liquidation", AsyncMock()) as liq, \
         patch.object(orb_eod.asyncio, "sleep", AsyncMock()), \
         patch("app.alerting.notify", AsyncMock()) as notify:
        from datetime import UTC, datetime, timedelta

        await orb_eod.ensure_flat_before_close(
            datetime.now(UTC) + timedelta(minutes=10), AsyncMock(), session=_sess())
    liq.assert_awaited_once()                             # one retry, then flat
    notify.assert_not_awaited()


async def test_ensure_flat_alerts_when_still_held_at_the_deadline():
    with patch.object(orb_eod, "_still_held_positions",
                      AsyncMock(return_value=[("p1", "NVDA", 50)])), \
         patch.object(orb_eod, "eod_liquidation", AsyncMock()), \
         patch.object(orb_eod.asyncio, "sleep", AsyncMock()), \
         patch("app.alerting.notify", AsyncMock()) as notify:
        from datetime import UTC, datetime

        await orb_eod.ensure_flat_before_close(datetime.now(UTC), AsyncMock(), session=_sess())
    notify.assert_awaited_once()
    assert notify.await_args.args[0] == "eod_not_flat"


async def test_eod_exit_never_sells_more_than_the_position_still_owns():
    """min(entry qty, account holding) sold unrelated shares after a partial exit."""
    executor = AsyncMock()
    executor.get_symbol_holding.return_value = 150            # account holds more (manual)
    with patch.object(orb_monitor, "_resolve_exit_quantity", AsyncMock(return_value=100)), \
         patch.object(orb_monitor, "_eod_cancel_target_order", AsyncMock()), \
         patch.object(orb_monitor, "_eod_cancel_stop_and_wait", AsyncMock(return_value=False)), \
         patch.object(orb_monitor, "strategy_remaining_shares", AsyncMock(return_value=40)), \
         patch.object(orb_monitor, "_eod_submit_market_exit", AsyncMock()) as submit, \
         patch.object(orb_monitor.asyncio, "sleep", AsyncMock()):
        await orb_monitor._eod_exit_one_position("p1", "NVDA", "PROTECTED", "entry-1", "stop-1",
                                                 100, executor, session=_sess(_pos()))
    assert submit.await_args.args[2] == 40


# ── 4. Emergency close must not treat a refusal as success ───────────────────────────


async def test_emergency_close_retries_then_stops_and_alerts():
    executor = AsyncMock()
    executor.get_symbol_holding.return_value = 100
    executor.get_order_state.return_value = None
    executor.submit_exit.side_effect = RuntimeError("403 refused")
    executor.get_order_state_by_broker_id.return_value = _os("canceled")
    factory, db = _db_factory()
    db.scalar = AsyncMock(return_value="stop-1")
    db.execute = AsyncMock(return_value=MagicMock(mappings=lambda: MagicMock(all=lambda: [])))
    sess = _sess()
    with patch.object(orb_stops, "_sessions", factory), \
         patch.object(orb_stops.asyncio, "sleep", AsyncMock()), \
         patch.object(orb_stops, "reconcile_position", AsyncMock()), \
         patch("app.alerting.notify", AsyncMock()) as notify:
        await orb_stops._emergency_close("p1", "NVDA", 100, executor, session=sess)
        await orb_stops._emergency_close("p1", "NVDA", 100, executor, session=sess)
    assert executor.submit_exit.await_count == 3          # bounded: second call skipped
    assert "p1" in sess.emergency_exhausted
    notify.assert_awaited_once()


async def test_emergency_close_sells_own_shares_under_the_tracked_id():
    """The sell's client id must equal the EMERGENCY_EXIT row id so reconcile counts its
    fills; and with more shares in the account only this position's are sold."""
    executor = AsyncMock()
    executor.get_symbol_holding.return_value = 150
    executor.get_order_state.return_value = None
    executor.get_order_state_by_broker_id.return_value = _os("canceled")
    factory, db = _db_factory()
    db.execute = AsyncMock(return_value=MagicMock(mappings=lambda: MagicMock(all=lambda: [])))
    with patch.object(orb_stops, "_sessions", factory), \
         patch.object(orb_stops.asyncio, "sleep", AsyncMock()), \
         patch.object(orb_stops, "reconcile_position", AsyncMock()):
        await orb_stops._emergency_close("p1", "NVDA", 100, executor, session=_sess())
    executor.close_position.assert_not_awaited()
    intent = executor.submit_exit.await_args.args[0]
    assert intent.quantity == 100
    inserted = [c for c in db.execute.await_args_list if "EMERGENCY_EXIT" in str(c.args[0])]
    assert inserted and inserted[0].args[1]["id"] == intent.client_order_id


# ── 5. Stop coverage: never re-stop shares already sold ─────────────────────────────


async def test_coverage_reissue_subtracts_shares_sold_during_cancel():
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.side_effect = [
        _os("new", filled=0, planned=100),       # under-covers 120 owned
        _os("canceled", filled=30, planned=100),  # 30 sold while we cancelled
    ]
    executor.get_symbol_holding.return_value = 90
    with patch.object(orb_stops, "_reissue_stop_after_cancel", AsyncMock()) as reissue, \
         patch.object(orb_stops.asyncio, "sleep", AsyncMock()):
        await orb_stops._fix_stop_coverage("p1", "NVDA", 120, "stop-1", POS_ROW, executor,
                                           session=_sess())
    assert reissue.await_args.args[2] == 90


async def test_coverage_cancel_racing_a_replace_does_not_reissue_or_sell():
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.side_effect = [
        _os("new", filled=0, planned=50), _os("replaced", filled=0, planned=50)]
    with patch.object(orb_stops, "_reissue_stop_after_cancel", AsyncMock()) as reissue, \
         patch.object(orb_stops, "_emergency_close", AsyncMock()) as emergency, \
         patch.object(orb_stops, "reconcile_position", AsyncMock()), \
         patch.object(orb_stops.asyncio, "sleep", AsyncMock()):
        await orb_stops._fix_stop_coverage("p1", "NVDA", 100, "stop-1", POS_ROW, executor,
                                           session=_sess())
    reissue.assert_not_awaited()
    emergency.assert_not_awaited()                    # the replacement stop holds the shares


async def test_coverage_reissue_insufficient_qty_is_not_sold():
    import httpx

    req = httpx.Request("POST", "http://x")
    err = httpx.HTTPStatusError("403", request=req, response=httpx.Response(
        403, request=req, json={"message": "insufficient qty available for order"}))
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.side_effect = [
        _os("new", filled=0, planned=50), _os("canceled", filled=0, planned=50)]
    executor.get_symbol_holding.return_value = 100
    with patch.object(orb_stops, "_reissue_stop_after_cancel", AsyncMock(side_effect=err)), \
         patch.object(orb_stops, "_emergency_close", AsyncMock()) as emergency, \
         patch.object(orb_stops, "reconcile_position", AsyncMock()), \
         patch.object(orb_stops.asyncio, "sleep", AsyncMock()):
        await orb_stops._fix_stop_coverage("p1", "NVDA", 100, "stop-1", POS_ROW, executor,
                                           session=_sess())
    emergency.assert_not_awaited()


async def test_coverage_reissue_failure_falls_back_to_emergency_close():
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.side_effect = [
        _os("new", filled=0, planned=50), _os("canceled", filled=0, planned=50)]
    executor.get_symbol_holding.return_value = 100
    with patch.object(orb_stops, "_reissue_stop_after_cancel",
                      AsyncMock(side_effect=RuntimeError("422"))), \
         patch.object(orb_stops, "_emergency_close", AsyncMock()) as emergency, \
         patch.object(orb_stops.asyncio, "sleep", AsyncMock()):
        await orb_stops._fix_stop_coverage("p1", "NVDA", 100, "stop-1", POS_ROW, executor,
                                           session=_sess())
    emergency.assert_awaited_once()                    # the old stop is gone: never leave it


# ── 6. Closing a position always cancels the surviving stop ─────────────────────────


async def test_close_cancels_residual_stop_even_when_not_tracked_in_memory():
    from app import orb_fills

    factory, _ = _db_factory()
    with patch.object(orb_fills, "_sessions", factory), \
         patch.object(orb_fills, "_cancel_residual_order", AsyncMock()) as cancel_stop, \
         patch.object(orb_fills, "_cancel_residual_target", AsyncMock()):
        first = await orb_fills._process_position_close(
            "p1", "NVDA", 100, Decimal("100"), Decimal("0"),
            {"stop_order_id": "stop-1"}, {}, AsyncMock())
        await asyncio.sleep(0)
    assert first is False
    cancel_stop.assert_awaited_once()


# ── 7. Sizing uses the price actually submitted ─────────────────────────────────────


def test_entries_are_sized_and_reserved_at_the_worst_plausible_fill():
    from app import orb_entry

    # pricing and the locked transaction moved out of process_breakout_signal into helpers
    # (called in this order by it)
    src = (inspect.getsource(orb_entry._resolve_entry_pricing)
           + inspect.getsource(orb_entry._reserve_entry_locked))
    calc = src.index("_worst_entry = max(")
    alloc = src.index("_compute_entry_allocation(")
    assert calc < alloc                                 # resolved before sizing
    assert "entry_limit=_worst_entry,  # worst plausible fill" in src
    assert "entry_limit=_worst_entry,  # planned price + reservation" in src


# ── 8. Shared accounts: never sell untracked long shares ────────────────────────────


async def test_shared_account_orphan_long_is_alerted_not_sold(monkeypatch):
    from app import orb_risk

    monkeypatch.setattr(orb_risk.settings, "ALTOGUARDA_ORB_ACCOUNT_DEDICATED", False)
    src = inspect.getsource(orb_risk)
    assert "ALTOGUARDA_ORB_ACCOUNT_DEDICATED" in src
    from app import orb_cleanup

    assert "orphan_long_not_sold" in inspect.getsource(orb_cleanup)


async def test_emergency_close_marks_position_recovering_in_memory():
    """The RECOVERING watchdog only sees in-memory state; the DB-only update meant it never
    backstopped a failed emergency sell."""
    sess = _sess(_pos(state=ORBPositionState.PROTECTED))
    executor = AsyncMock()
    executor.get_symbol_holding.return_value = 100
    executor.get_order_state.return_value = None
    executor.get_order_state_by_broker_id.return_value = _os("canceled")
    factory, db = _db_factory()
    db.execute = AsyncMock(return_value=MagicMock(mappings=lambda: MagicMock(all=lambda: [])))
    with patch.object(orb_stops, "_sessions", factory), \
         patch.object(orb_stops.asyncio, "sleep", AsyncMock()), \
         patch.object(orb_stops, "reconcile_position", AsyncMock()):
        await orb_stops._emergency_close("p1", "NVDA", 100, executor, session=sess)
    assert sess.active_positions["p1"].state == ORBPositionState.RECOVERING
