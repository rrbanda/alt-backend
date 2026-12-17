"""Session exit counters come from the sell order that filled, not the P&L sign.

Regression (2026-12-16 session): PLAY closed +$130.56 by the 15:45 EOD market EXIT, but
session_stats recorded target_hit=1, eod=0 — every winner was labelled a target hit (there
is no profit target, ADR-008) and every loser "stopped", even when liquidated at EOD.
Also: the live API divided the persisted gross_pnl (already USD) by 100 again.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app import orb_monitor
from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState
from app.orb_fills import _accumulate_fill_data
from app.orb_utilities import classify_exit
from app.routers.live import _exit_reason, _stats_gross_pnl_usd

# ── classify_exit ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("fills", "expected"),
    [
        ({"EXIT": 384}, "eod"),
        ({"STOP": 100}, "stopped"),
        ({"EMERGENCY_EXIT": 50}, "emergency"),
        ({"TARGET": 10}, "target_hit"),
        ({}, "unknown"),
        ({"STOP": 0, "EXIT": 0}, "unknown"),
        ({"STOP": 60, "EXIT": 40}, "stopped"),        # most shares sold wins
        ({"STOP": 30, "EXIT": 70}, "eod"),
        ({"STOP": 50, "EXIT": 50}, "eod"),            # tie → liquidation type first
        ({"ENTRY": 100}, "unknown"),                  # buys are never an exit
    ],
)
def test_classify_exit(fills: dict[str, int], expected: str) -> None:
    assert classify_exit(fills) == expected


def test_trades_api_exit_reason_uses_sell_types_not_pnl() -> None:
    # 12-16 PLAY: bracket STOP + legacy TARGET rows exist, EOD EXIT submitted → eod
    assert _exit_reason(["EXIT", "STOP", "TARGET"]) == "eod"
    assert _exit_reason(["STOP", "TARGET"]) == "stopped"
    assert _exit_reason(["EMERGENCY_EXIT", "STOP"]) == "emergency"
    assert _exit_reason(None) == "unknown"


def test_persisted_gross_pnl_is_already_usd() -> None:
    # orb_sessions.session_stats for 2026-12-16 holds 130.56 (USD), not 13056 cents
    assert _stats_gross_pnl_usd({"gross_pnl": 130.56}) == 130.56
    assert _stats_gross_pnl_usd({"gross_pnl": -85.19}) == -85.19
    assert _stats_gross_pnl_usd({}) == 0.0
    assert _stats_gross_pnl_usd({"gross_pnl": None}) == 0.0


# ── _accumulate_fill_data records sold qty per command type ──────────────────────────


def _os(status: str, filled: int, oid: str, price: str = "6.46") -> SimpleNamespace:
    return SimpleNamespace(status=status, filled_qty=filled, broker_order_id=oid,
                           replaced_by=None, avg_price=Decimal(price))


@pytest.mark.asyncio
async def test_accumulator_reports_sell_fills_by_type() -> None:
    orders = {
        "entry-cid": _os("filled", 384, "b-entry", "6.12"),
        "stop-cid": _os("canceled", 0, "b-stop"),       # EOD cancels the stop first
        "target-cid": _os("canceled", 0, "b-target"),
        "exit-cid": _os("filled", 384, "b-exit"),
    }
    ex = AsyncMock()
    ex.get_order_state.side_effect = lambda cid: orders[cid]
    rows = [
        {"id": "entry-cid", "command_type": "ENTRY", "payload": {}},
        {"id": "stop-cid", "command_type": "STOP", "payload": {}},
        {"id": "target-cid", "command_type": "TARGET", "payload": {}},
        {"id": "exit-cid", "command_type": "EXIT", "payload": {}},
    ]
    by_type: dict[str, int] = {}
    buy, _, sold, _, _, _, _ = await _accumulate_fill_data(
        rows, {"broker_order_id": "b-entry", "stop_order_id": "b-stop"}, ex,
        sell_fills_by_type=by_type,
    )
    assert (buy, sold) == (384, 384)
    assert by_type == {"EXIT": 384}
    assert classify_exit(by_type) == "eod"


@pytest.mark.asyncio
async def test_accumulator_counts_duplicate_broker_order_once_per_type() -> None:
    # Two STOP rows resolving to the same broker order (breakeven replace) → counted once
    ex = AsyncMock()
    ex.get_order_state.side_effect = lambda cid: _os("filled", 100, "b-stop", "99")
    rows = [
        {"id": "s1", "command_type": "STOP", "payload": {}},
        {"id": "s2", "command_type": "STOP", "payload": {}},
    ]
    by_type: dict[str, int] = {}
    await _accumulate_fill_data(rows, {"broker_order_id": None, "stop_order_id": None}, ex,
                                sell_fills_by_type=by_type)
    assert by_type == {"STOP": 100}


@pytest.mark.asyncio
async def test_accumulator_without_dict_is_unchanged() -> None:
    ex = AsyncMock()
    ex.get_order_state.side_effect = lambda cid: _os("filled", 10, "b1")
    out = await _accumulate_fill_data(
        [{"id": "x", "command_type": "EXIT", "payload": {}}],
        {"broker_order_id": None, "stop_order_id": None}, ex,
    )
    assert len(out) == 7 and out[2] == 10


# ── reconcile_position close path updates the right counters ─────────────────────────


def _session() -> ORBSessionState:
    s = ORBSessionState(session_id="sid-1", session_date=date(2026, 12, 16))
    s.active_positions["p1"] = ORBPosition(
        position_id="p1", symbol="PLAY", state=ORBPositionState.EXITING, session_id="sid-1")
    s.session_stats = {"stopped": 0, "target_hit": 0, "eod": 0, "emergency": 0, "losses": 0,
                       "gross_pnl": 0}
    return s


async def _close(sess: ORBSessionState, sell_type: str, exit_price: str) -> None:
    async def acc(rows, pos_row, executor, sell_fills_by_type=None):
        assert sell_fills_by_type is not None, "reconcile must ask for sell fills by type"
        sell_fills_by_type[sell_type] = 384
        return (384, Decimal("6.12") * 384, 384, Decimal(exit_price) * 384, True, False, None)

    pos_row = {"symbol": "PLAY", "broker_order_id": "b-entry", "state": "EXITING",
               "stop_order_id": "b-stop", "planned_stop_price": "5.70"}
    with patch.object(orb_monitor, "_load_position_records",
                      AsyncMock(return_value=([], pos_row))), \
         patch.object(orb_monitor, "_adopt_bracket_legs", AsyncMock(return_value=False)), \
         patch.object(orb_monitor, "_accumulate_fill_data", acc), \
         patch.object(orb_monitor, "_process_position_close", AsyncMock(return_value=True)):
        await orb_monitor.reconcile_position("p1", AsyncMock(), session=sess)


@pytest.mark.asyncio
async def test_eod_winner_counts_eod_not_target_hit() -> None:
    sess = _session()
    await _close(sess, "EXIT", "6.46")                    # +$130.56, like PLAY on 12-16
    st = sess.session_stats
    assert (st["eod"], st["target_hit"], st["stopped"], st["losses"]) == (1, 0, 0, 0)
    assert sess.realized_pnl == Decimal("130.56")


@pytest.mark.asyncio
async def test_eod_loser_counts_eod_and_a_loss() -> None:
    sess = _session()
    await _close(sess, "EXIT", "5.90")
    st = sess.session_stats
    assert (st["eod"], st["stopped"], st["losses"]) == (1, 0, 1)


@pytest.mark.asyncio
async def test_stop_loser_counts_stopped_and_a_loss() -> None:
    sess = _session()
    await _close(sess, "STOP", "5.70")
    st = sess.session_stats
    assert (st["stopped"], st["eod"], st["losses"]) == (1, 0, 1)


@pytest.mark.asyncio
async def test_breakeven_stop_winner_counts_stopped_without_a_loss() -> None:
    sess = _session()
    await _close(sess, "STOP", "6.20")
    st = sess.session_stats
    assert (st["stopped"], st["target_hit"], st["losses"]) == (1, 0, 0)


def test_circuit_breaker_reads_losses_counter() -> None:
    """Every losing close (stop, EOD or emergency) must still feed the breaker."""
    import inspect

    from app import orb_entry

    src = inspect.getsource(orb_entry)
    assert 'consecutive_losses=sess.session_stats.get("losses", 0)' in src


@pytest.mark.asyncio
async def test_unfilled_entry_close_counts_no_exit() -> None:
    """2026-12-17 KMX: a limit entry that never filled (TTL cancel) closes with 0 shares.
    It must not count as stopped / unknown / a loss."""
    sess = _session()

    async def acc(rows, pos_row, executor, sell_fills_by_type=None):
        return (0, Decimal("0"), 0, Decimal("0"), True, False, None)

    pos_row = {"symbol": "KMX", "broker_order_id": "b-entry", "state": "SUBMITTED",
               "stop_order_id": None, "planned_stop_price": "52.20"}
    with patch.object(orb_monitor, "_load_position_records",
                      AsyncMock(return_value=([], pos_row))), \
         patch.object(orb_monitor, "_adopt_bracket_legs", AsyncMock(return_value=False)), \
         patch.object(orb_monitor, "_accumulate_fill_data", acc), \
         patch.object(orb_monitor, "_process_position_close", AsyncMock(return_value=True)):
        await orb_monitor.reconcile_position("p1", AsyncMock(), session=sess)
    st = sess.session_stats
    assert (st["stopped"], st["eod"], st["emergency"], st["losses"]) == (0, 0, 0, 0)
    assert "unknown" not in st and "no_fill" not in st
