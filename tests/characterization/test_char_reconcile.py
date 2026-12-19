"""Characterization tests for app.orb_monitor.reconcile_position.

Two layers:

A. Orchestration — every helper reconcile_position delegates to is replaced (in
   app.orb_monitor) by a mock, and the accumulated fill tuple is driven directly. Each
   case pins which helper is called with which arguments, the P&L / session_stats
   bookkeeping, the in-memory state transition and the one SQL statement the function
   issues itself (RECOVERING -> PROTECTED).

B. End to end — the real helpers (_load_position_records, _adopt_bracket_legs,
   _accumulate_fill_data, _process_position_close, _update_active_position_quantity,
   _fix_stop_coverage, _cancel_partial_entry_remainder) run against FakeDB and a mocked
   executor; ``_sessions`` is patched in every ORB module. Pins the SQL and broker calls of
   the main state transitions.

Tests only: production code is not modified.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app import orb_monitor
from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState, OrderState
from app.orb_monitor import reconcile_position
from tests.characterization._fakes import FakeDB, FakeSessions, heads, patch_sessions, seq

SID = "char-sess-2030-01-02"
# The terminal close UPDATE in orb_fills._process_position_close (CLOSED, or CANCELED for
# an entry that never filled).
_CLOSE_SQL = "ELSE 'CLOSED' END"
PID = "pid-aaaa-0000000000000000000000000000"
SYM = "AAAA"


def _sess(**over: Any) -> ORBSessionState:
    return ORBSessionState(session_id=SID, session_date=date(2030, 1, 2), **over)


def _mem(state: ORBPositionState, **over: Any) -> ORBPosition:
    return ORBPosition(position_id=PID, symbol=SYM, state=state, session_id=SID, **over)


def _pos_row(state: str = "PROTECTED", **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "symbol": SYM, "state": state, "actual_quantity": None, "actual_avg_entry": None,
        "actual_stop_price": None, "broker_order_id": "brk-entry", "stop_order_id": None,
        "session_id": SID, "planned_quantity": 100, "planned_entry_price": Decimal("20.10"),
        "planned_stop_price": Decimal("19.00"), "planned_risk_usd": Decimal("111.00"),
    }
    row.update(over)
    return row


ENTRY_CMD = {"id": PID, "command_type": "ENTRY", "payload": "{}", "terminal_state": None}


# ═════════════════════════════════════════════════════════════════════════════
# A. Orchestration
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class Acc:
    buy: int = 0
    buy_cost: Decimal = Decimal("0")
    sell: int = 0
    sell_proceeds: Decimal = Decimal("0")
    entries_terminal: bool = True
    active_stop: bool = False
    stop_id: str | None = None
    fills: dict[str, int] | None = None


@dataclass
class Mocks:
    load: AsyncMock
    adopt: AsyncMock
    acc: AsyncMock
    cover: AsyncMock
    partial: AsyncMock
    close: AsyncMock
    place: AsyncMock
    update: AsyncMock
    db: FakeDB


@contextlib.contextmanager
def _orchestration(
    acc: Acc,
    pos_row: dict[str, Any] | None,
    *,
    cmd_rows: list[Any] | None = None,
    adopt: bool = False,
    reload: tuple[list[Any], Any] | None = None,
    first_close: bool = True,
) -> Iterator[Mocks]:
    cmds = cmd_rows if cmd_rows is not None else [ENTRY_CMD]
    loads: list[tuple[list[Any], Any]] = [(cmds, pos_row)]
    if reload is not None:
        loads.append(reload)

    async def _acc(cmd_rows: Any, pos_row: Any, executor: Any, sell_fills_by_type: dict[str, int]) -> tuple[Any, ...]:
        sell_fills_by_type.update(acc.fills or {})
        return (acc.buy, acc.buy_cost, acc.sell, acc.sell_proceeds, acc.entries_terminal,
                acc.active_stop, acc.stop_id)

    db = FakeDB()
    m = Mocks(
        load=AsyncMock(side_effect=loads), adopt=AsyncMock(return_value=adopt),
        acc=AsyncMock(side_effect=_acc), cover=AsyncMock(), partial=AsyncMock(),
        close=AsyncMock(return_value=first_close), place=AsyncMock(), update=AsyncMock(), db=db,
    )
    with patch_sessions(FakeSessions(db)), \
         patch.object(orb_monitor, "_load_position_records", m.load), \
         patch.object(orb_monitor, "_adopt_bracket_legs", m.adopt), \
         patch.object(orb_monitor, "_accumulate_fill_data", m.acc), \
         patch.object(orb_monitor, "_cover_oversold", m.cover), \
         patch.object(orb_monitor, "_cancel_partial_entry_remainder", m.partial), \
         patch.object(orb_monitor, "_process_position_close", m.close), \
         patch.object(orb_monitor, "_place_or_restore_stop", m.place), \
         patch.object(orb_monitor, "_update_active_position_quantity", m.update):
        yield m


def _only(m: Mocks, *called: str) -> None:
    for name in ("cover", "partial", "close", "place", "update"):
        mock: AsyncMock = getattr(m, name)
        if name in called:
            assert mock.await_count == 1, f"{name} should be awaited once"
        else:
            mock.assert_not_awaited()


async def test_missing_position_row_is_a_noop() -> None:
    sess = _sess()
    ex = AsyncMock()
    with _orchestration(Acc(), None) as m:
        result = await reconcile_position(PID, ex, session=sess)  # type: ignore[func-returns-value]
        assert result is None
    m.load.assert_awaited_once_with(PID)
    m.adopt.assert_not_awaited()
    m.acc.assert_not_awaited()
    _only(m)
    assert sess.session_stats == {} and sess.realized_pnl == 0
    assert ex.method_calls == []


async def test_adopted_legs_reload_records_and_continue_with_reloaded_rows() -> None:
    sess = _sess()
    reloaded_cmds = [ENTRY_CMD, {"id": "stop-cid", "command_type": "STOP", "payload": "{}",
                                 "terminal_state": None}]
    reloaded_row = _pos_row("PROTECTED", stop_order_id="brk-stop")
    acc = Acc(buy=100, buy_cost=Decimal("2000"), active_stop=True, stop_id="brk-stop")
    with _orchestration(acc, _pos_row("RECOVERING"), adopt=True,
                        reload=(reloaded_cmds, reloaded_row)) as m:
        await reconcile_position(PID, ex := AsyncMock(), session=sess)
    assert m.load.await_count == 2
    m.adopt.assert_awaited_once_with(PID, [ENTRY_CMD], _pos_row("RECOVERING"), ex, sess)
    assert m.acc.await_args is not None
    assert m.acc.await_args.args[:2] == (reloaded_cmds, reloaded_row)
    _only(m, "update")
    assert m.db.calls == []  # reloaded row is PROTECTED: no RECOVERING update


async def test_adopted_legs_then_row_vanishes_returns() -> None:
    with _orchestration(Acc(), _pos_row("RECOVERING"), adopt=True, reload=([], None)) as m:
        await reconcile_position(PID, AsyncMock(), session=_sess())
    assert m.load.await_count == 2
    m.acc.assert_not_awaited()
    _only(m)


async def test_accumulate_receives_rows_executor_and_fill_dict() -> None:
    ex = AsyncMock()
    row = _pos_row()
    with _orchestration(Acc(), row) as m:
        await reconcile_position(PID, ex, session=_sess())
    assert m.acc.await_args is not None
    args, kwargs = m.acc.await_args.args, m.acc.await_args.kwargs
    assert args == ([ENTRY_CMD], row, ex)
    assert set(kwargs) == {"sell_fills_by_type"} and kwargs["sell_fills_by_type"] == {}


# ── Close branch (remaining == 0 and all entries terminal) ──────────────────────


@pytest.mark.parametrize(
    ("label", "acc", "pnl", "avg_entry", "stats_before", "stats_after"),
    [
        ("stop_win", Acc(buy=100, buy_cost=Decimal("2000"), sell=100,
                         sell_proceeds=Decimal("2100"), fills={"STOP": 100}),
         Decimal("100"), Decimal("20"), {"consecutive_losses": 2},
         {"gross_pnl": 10000, "stopped": 1, "consecutive_losses": 0}),
        ("eod_loss", Acc(buy=100, buy_cost=Decimal("2000"), sell=100,
                         sell_proceeds=Decimal("1950"), fills={"EXIT": 100}),
         Decimal("-50"), Decimal("20"), {"consecutive_losses": 1, "losses": 3, "gross_pnl": -500},
         {"gross_pnl": -5500, "eod": 1, "losses": 4, "consecutive_losses": 2}),
        ("emergency_flat", Acc(buy=100, buy_cost=Decimal("2000"), sell=100,
                               sell_proceeds=Decimal("2000"), fills={"EMERGENCY_EXIT": 100}),
         Decimal("0"), Decimal("20"), {"consecutive_losses": 2},
         {"gross_pnl": 0, "emergency": 1, "consecutive_losses": 2}),
        ("no_fill_info", Acc(buy=100, buy_cost=Decimal("2000"), sell=100,
                             sell_proceeds=Decimal("2010"), fills={}),
         Decimal("10"), Decimal("20"), {},
         {"gross_pnl": 1000, "unknown": 1, "consecutive_losses": 0}),
        ("never_filled", Acc(), Decimal("0"), Decimal("0"), {"consecutive_losses": 1},
         {"gross_pnl": 0, "consecutive_losses": 1}),
    ],
)
async def test_close_branch_books_pnl_and_exit_counters(
    label: str, acc: Acc, pnl: Decimal, avg_entry: Decimal,
    stats_before: dict[str, int], stats_after: dict[str, int],
) -> None:
    sess = _sess(session_stats=dict(stats_before), realized_pnl=Decimal("5"))
    ex = AsyncMock()
    row = _pos_row("EXITING")
    with _orchestration(acc, row) as m:
        await reconcile_position(PID, ex, session=sess)
    m.close.assert_awaited_once_with(PID, SYM, acc.buy, avg_entry, pnl, row,
                                     sess.active_positions, ex)
    _only(m, "close")
    assert sess.realized_pnl == Decimal("5") + pnl
    assert sess.session_stats == stats_after


async def test_duplicate_close_does_not_book_pnl() -> None:
    """was_first_close=False (a concurrent reconcile already closed it): no P&L/stats."""
    sess = _sess(session_stats={"consecutive_losses": 1}, realized_pnl=Decimal("7"))
    acc = Acc(buy=100, buy_cost=Decimal("2000"), sell=100, sell_proceeds=Decimal("1900"),
              fills={"STOP": 100})
    with _orchestration(acc, _pos_row(), first_close=False) as m:
        await reconcile_position(PID, AsyncMock(), session=sess)
    m.close.assert_awaited_once()
    assert sess.realized_pnl == Decimal("7")
    assert sess.session_stats == {"consecutive_losses": 1}


@pytest.mark.parametrize(
    ("label", "acc", "row_over", "entry", "pnl"),
    [
        # missing entry price -> planned entry (20.10)
        ("no_entry_price", Acc(buy=100, sell=100, sell_proceeds=Decimal("1950"),
                               fills={"STOP": 100}),
         {}, Decimal("20.10"), Decimal("-60.00")),
        # missing exit price -> min(actual stop, entry)
        ("no_exit_price", Acc(buy=100, buy_cost=Decimal("2000"), sell=100, fills={"STOP": 100}),
         {"actual_stop_price": Decimal("19.40")}, Decimal("20"), Decimal("-60.00")),
        # missing exit price, no actual stop -> planned stop
        ("no_exit_planned_stop", Acc(buy=100, buy_cost=Decimal("2000"), sell=100,
                                     fills={"STOP": 100}),
         {}, Decimal("20"), Decimal("-100.00")),
        # both missing -> planned entry and min(planned stop, planned entry)
        ("both_missing", Acc(buy=100, sell=100, fills={"STOP": 100}),
         {}, Decimal("20.10"), Decimal("-110.00")),
        # no stop and no exit price -> exit unknown -> P&L 0
        ("no_prices_no_stop", Acc(buy=100, buy_cost=Decimal("2000"), sell=100,
                                  fills={"STOP": 100}),
         {"planned_stop_price": None}, Decimal("20"), Decimal("0")),
    ],
)
async def test_close_with_missing_fill_price_uses_conservative_fallback(
    label: str, acc: Acc, row_over: dict[str, Any], entry: Decimal, pnl: Decimal
) -> None:
    sess = _sess()
    row = _pos_row(**row_over)
    with _orchestration(acc, row) as m:
        await reconcile_position(PID, ex := AsyncMock(), session=sess)
    m.close.assert_awaited_once_with(PID, SYM, 100, entry, pnl, row, sess.active_positions, ex)
    assert sess.realized_pnl == pnl


async def test_oversold_covers_then_closes_with_bought_quantity() -> None:
    sess = _sess()
    acc = Acc(buy=100, buy_cost=Decimal("2000"), sell=130, sell_proceeds=Decimal("2730"),
              fills={"STOP": 100, "EXIT": 30})
    with _orchestration(acc, _pos_row()) as m:
        await reconcile_position(PID, ex := AsyncMock(), session=sess)
    m.cover.assert_awaited_once_with(PID, SYM, 30, ex, sess)
    # avg exit 21.00 over the 100 bought shares
    assert m.close.await_args is not None
    assert m.close.await_args.args[2:5] == (100, Decimal("20"), Decimal("100"))
    assert sess.session_stats["stopped"] == 1
    _only(m, "cover", "close")


# ── Partial / working entries ─────────────────────────────────────────────────


async def test_partial_fill_with_working_entry_cancels_remainder_only() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.SUBMITTED)})
    row = _pos_row("SUBMITTED")
    acc = Acc(buy=40, buy_cost=Decimal("800"), entries_terminal=False)
    with _orchestration(acc, row) as m:
        await reconcile_position(PID, ex := AsyncMock(), session=sess)
    m.partial.assert_awaited_once_with(PID, SYM, row, ex, sess)
    _only(m, "partial")
    assert sess.active_positions[PID].state == ORBPositionState.SUBMITTED


async def test_partial_fill_with_held_leg_updates_quantity_but_stays_submitted() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.SUBMITTED)})
    row = _pos_row("PROTECTED")
    acc = Acc(buy=40, buy_cost=Decimal("800"), entries_terminal=False, active_stop=True,
              stop_id="brk-stop")
    with _orchestration(acc, row) as m:
        await reconcile_position(PID, ex := AsyncMock(), session=sess)
    _only(m, "partial", "update")
    m.update.assert_awaited_once_with(PID, SYM, 40, Decimal("20"), sess.active_positions,
                                      "brk-stop", 40, row, ex, session=sess)
    assert sess.active_positions[PID].state == ORBPositionState.SUBMITTED


async def test_unfilled_working_entry_does_nothing() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.SUBMITTED)})
    with _orchestration(Acc(entries_terminal=False), _pos_row("SUBMITTED")) as m:
        await reconcile_position(PID, AsyncMock(), session=sess)
    _only(m)
    assert m.db.calls == [] and sess.session_stats == {}
    assert sess.active_positions[PID].state == ORBPositionState.SUBMITTED


# ── Shares held, no active stop -> place/restore ───────────────────────────────


@pytest.mark.parametrize("db_state", ["PROTECTED", "EXITING", "RECOVERING"])
async def test_unprotected_shares_delegate_to_place_or_restore_stop(db_state: str) -> None:
    """The EOD / EXITING guards live inside _place_or_restore_stop (covered in
    tests/surface/test_reconcile_eod.py); reconcile always delegates."""
    sess = _sess(active_positions={PID: _mem(ORBPositionState.PROTECTED, eod_exit_attempted=True)})
    row = _pos_row(db_state)
    acc = Acc(buy=100, buy_cost=Decimal("2005"), sell=30, sell_proceeds=Decimal("600"))
    with _orchestration(acc, row) as m:
        await reconcile_position(PID, ex := AsyncMock(), session=sess)
    m.place.assert_awaited_once_with(PID, SYM, 70, 100, Decimal("20.05"), row,
                                     sess.active_positions, ex, session=sess)
    _only(m, "place")
    assert m.db.calls == []
    assert sess.active_positions[PID].state == ORBPositionState.PROTECTED


# ── Shares held, active stop -> protect + update quantity ──────────────────────


@pytest.mark.parametrize(
    ("label", "mem", "db_state", "stop_id", "row_stop", "mem_after", "db_update"),
    [
        ("submitted_to_protected", ORBPositionState.SUBMITTED, "PROTECTED", "brk-stop", None,
         ORBPositionState.PROTECTED, False),
        ("recovering_to_protected", ORBPositionState.RECOVERING, "RECOVERING", "brk-stop", None,
         ORBPositionState.PROTECTED, True),
        ("evidence_from_row", ORBPositionState.RECOVERING, "RECOVERING", None, "brk-stop-row",
         ORBPositionState.PROTECTED, True),
        ("no_evidence", ORBPositionState.RECOVERING, "RECOVERING", None, None,
         ORBPositionState.RECOVERING, False),
        ("already_protected", ORBPositionState.PROTECTED, "PROTECTED", "brk-stop", None,
         ORBPositionState.PROTECTED, False),
        ("exiting_untouched", ORBPositionState.EXITING, "EXITING", "brk-stop", None,
         ORBPositionState.EXITING, False),
        ("not_in_memory", None, "RECOVERING", "brk-stop", None, None, True),
    ],
)
async def test_active_stop_branch(
    label: str, mem: ORBPositionState | None, db_state: str, stop_id: str | None,
    row_stop: str | None, mem_after: ORBPositionState | None, db_update: bool,
) -> None:
    sess = _sess()
    if mem is not None:
        sess.active_positions[PID] = _mem(mem)
    row = _pos_row(db_state, stop_order_id=row_stop)
    acc = Acc(buy=100, buy_cost=Decimal("2000"), active_stop=True, stop_id=stop_id)
    with _orchestration(acc, row) as m:
        await reconcile_position(PID, ex := AsyncMock(), session=sess)
    _only(m, "update")
    m.update.assert_awaited_once_with(PID, SYM, 100, Decimal("20"), sess.active_positions,
                                      stop_id, 100, row, ex, session=sess)
    if mem_after is None:
        assert PID not in sess.active_positions
    else:
        assert sess.active_positions[PID].state == mem_after
    if db_update:
        call = m.db.one("UPDATE orb_positions")
        assert call.sql == "UPDATE orb_positions SET state='PROTECTED' WHERE id=:pid AND state='RECOVERING'"
        assert call.params == {"pid": PID} and call.begin
    else:
        assert m.db.calls == []


async def test_active_stop_with_eod_attempted_keeps_submitted() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.SUBMITTED, eod_exit_attempted=True)})
    acc = Acc(buy=100, buy_cost=Decimal("2000"), active_stop=True, stop_id="brk-stop")
    with _orchestration(acc, _pos_row("PROTECTED")) as m:
        await reconcile_position(PID, AsyncMock(), session=sess)
    assert sess.active_positions[PID].state == ORBPositionState.SUBMITTED
    _only(m, "update")


async def test_recovering_restored_clears_recovering_timer() -> None:
    from datetime import UTC, datetime

    pos = _mem(ORBPositionState.RECOVERING, recovering_since=datetime(2030, 1, 2, 15, tzinfo=UTC))
    sess = _sess(active_positions={PID: pos})
    acc = Acc(buy=100, buy_cost=Decimal("2000"), active_stop=True, stop_id="brk-stop")
    with _orchestration(acc, _pos_row("RECOVERING")):
        await reconcile_position(PID, AsyncMock(), session=sess)
    assert pos.state == ORBPositionState.PROTECTED and pos.recovering_since is None


# ═════════════════════════════════════════════════════════════════════════════
# B. End to end through the real helpers
# ═════════════════════════════════════════════════════════════════════════════


def _os(bid: str, status: str, filled: int, price: str | None, planned: int = 0, **kw: Any) -> OrderState:
    return OrderState(broker_order_id=bid, client_order_id="", status=status, filled_qty=filled,
                      avg_price=Decimal(price) if price else None, planned_qty=planned, **kw)


def _executor(by_cid: dict[str, Any], by_bid: dict[str, Any] | None = None) -> AsyncMock:
    ex = AsyncMock()

    async def _cid(cid: str) -> Any:
        v = by_cid.get(cid)
        nxt = getattr(v, "next", None)
        return nxt() if nxt is not None else v

    async def _bid(bid: str) -> Any:
        return (by_bid or {}).get(bid)

    ex.get_order_state = AsyncMock(side_effect=_cid)
    ex.get_order_state_by_broker_id = AsyncMock(side_effect=_bid)
    return ex


def _records_db(cmds: Any, row: Any) -> FakeDB:
    return FakeDB(rows=[
        ("FROM orb_commands WHERE position_id=:pid ORDER BY submitted_at", cmds),
        ("FROM orb_positions WHERE id=:pid", row),
    ])


def _writes(db: FakeDB) -> list[Any]:
    return [c for c in db.calls if not c.sql.startswith("SELECT")]


STOP_CID = "stop-cid-aaaa"
STOP_CMD = {"id": STOP_CID, "command_type": "STOP",
            "payload": json.dumps({"broker_order_id": "brk-stop"}), "terminal_state": None}
EXIT_CMD = {"id": "exit-cid-aaaa", "command_type": "EXIT",
            "payload": json.dumps({"broker_order_id": "brk-exit"}), "terminal_state": None}


@contextlib.contextmanager
def _e2e(db: FakeDB) -> Iterator[dict[str, AsyncMock]]:
    mocks = {"residual_stop": AsyncMock(), "residual_target": AsyncMock(), "cancel_ttl": AsyncMock()}
    with patch_sessions(FakeSessions(db)), \
         patch("app.orb_fills._cancel_residual_order", mocks["residual_stop"]), \
         patch("app.orb_fills._cancel_residual_target", mocks["residual_target"]), \
         patch("app.orb_entry._cancel_if_unfilled", mocks["cancel_ttl"]):
        yield mocks


async def _drain() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def test_e2e_oto_fill_submitted_to_protected() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.SUBMITTED, stop_order_id="brk-stop")})
    row = _pos_row("PROTECTED", stop_order_id="brk-stop", actual_stop_price=Decimal("19.00"))
    db = _records_db([ENTRY_CMD, STOP_CMD], [row])
    entry = _os("brk-entry", "filled", 100, "20.05", planned=100)
    stop = _os("brk-stop", "new", 0, None, planned=100)
    ex = _executor({PID: entry, STOP_CID: stop}, {"brk-stop": stop})
    with _e2e(db) as mocks:
        await reconcile_position(PID, ex, session=sess)
        await _drain()
    assert sess.active_positions[PID].state == ORBPositionState.PROTECTED
    assert sess.active_positions[PID].actual_quantity == 100
    w = _writes(db)
    assert [c.sql for c in w] == [
        "UPDATE orb_positions SET actual_quantity=:qty, actual_avg_entry=:entry WHERE id=:pid"]
    assert w[0].params == {"qty": 100, "entry": "20.05", "pid": PID}
    assert [c.args for c in ex.get_order_state.await_args_list] == [(PID,), (STOP_CID,)]
    # stop coverage check: stop covers 100 of 100 -> no cancel
    ex.get_order_state_by_broker_id.assert_awaited_once_with("brk-stop")
    ex.cancel_order.assert_not_awaited()
    ex.submit_stop.assert_not_awaited()
    mocks["cancel_ttl"].assert_not_called()
    assert sess.session_stats == {} and sess.realized_pnl == 0


async def test_e2e_recovering_adopts_bracket_legs_via_client_order_id() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.RECOVERING)})
    row1 = _pos_row("RECOVERING", broker_order_id=None)
    row2 = _pos_row("PROTECTED", broker_order_id="brk-entry", stop_order_id="brk-leg-stop")
    adopted_stop = {"id": "adopted", "command_type": "STOP",
                    "payload": json.dumps({"broker_order_id": "brk-leg-stop"}),
                    "terminal_state": None}
    db = _records_db(seq([ENTRY_CMD], [ENTRY_CMD, adopted_stop]), seq([row1], [row2]))
    entry = _os("brk-entry", "filled", 100, "20.05", planned=100, stop_leg_id="brk-leg-stop")
    leg = _os("brk-leg-stop", "held", 0, None, planned=100)
    ex = _executor({PID: entry, "adopted": leg}, {"brk-leg-stop": leg})
    with _e2e(db) as mocks:
        await reconcile_position(PID, ex, session=sess)
        await _drain()

    import hashlib

    stop_cid = hashlib.sha256(f"stop:{PID}:100".encode()).hexdigest()[:32]
    w = _writes(db)
    assert heads(db, 4)[:4] == [
        "SELECT id, command_type, payload,", "SELECT symbol, state, actual_quantity,",
        "INSERT INTO orb_commands (id,", "UPDATE orb_positions SET state='PROTECTED',",
    ]
    ins, upd = w[0], w[1]
    assert ins.params is not None and ins.params["id"] == stop_cid and ins.params["ctype"] == "STOP"
    assert json.loads(ins.params["payload"]) == {
        "symbol": SYM, "qty": 100, "broker_order_id": "brk-leg-stop", "adopted": True}
    assert upd.params == {"oid": "brk-entry", "soid": "brk-leg-stop", "stop": "19.00", "pid": PID}
    assert "WHERE id=:pid AND state IN ('SUBMITTED','RECOVERING')" in upd.sql
    assert ins.txn == upd.txn and ins.begin
    # records reloaded, then quantity persisted
    assert [c.sql for c in w[2:]] == [
        "UPDATE orb_positions SET actual_quantity=:qty, actual_avg_entry=:entry WHERE id=:pid"]
    pos = sess.active_positions[PID]
    assert pos.state == ORBPositionState.PROTECTED  # RECOVERING -> SUBMITTED -> PROTECTED
    assert (pos.broker_order_id, pos.stop_order_id, pos.actual_quantity) == (
        "brk-entry", "brk-leg-stop", 100)
    mocks["cancel_ttl"].assert_not_called()  # entry already filled


async def test_e2e_recovering_adopt_with_unfilled_open_entry_rearms_ttl_cancel() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.RECOVERING)})
    row1 = _pos_row("RECOVERING", broker_order_id=None)
    row2 = _pos_row("PROTECTED", stop_order_id="brk-leg-stop")
    adopted_stop = {"id": "adopted", "command_type": "STOP",
                    "payload": json.dumps({"broker_order_id": "brk-leg-stop"}),
                    "terminal_state": None}
    db = _records_db(seq([ENTRY_CMD], [ENTRY_CMD, adopted_stop]), seq([row1], [row2]))
    entry = _os("brk-entry", "new", 0, None, planned=100, stop_leg_id="brk-leg-stop")
    leg = _os("brk-leg-stop", "held", 0, None, planned=100)
    ex = _executor({PID: entry, "adopted": leg}, {"brk-leg-stop": leg})
    with _e2e(db) as mocks:
        await reconcile_position(PID, ex, session=sess)
        await _drain()
    mocks["cancel_ttl"].assert_called_once_with(PID, "brk-entry", SYM, ex, session=sess)
    # nothing filled and the entry is working: no close, no stop, no quantity write
    assert [" ".join(c.sql.split(" ")[:4]) for c in _writes(db)] == [
        "INSERT INTO orb_commands (id,", "UPDATE orb_positions SET state='PROTECTED',"]
    assert sess.active_positions[PID].state == ORBPositionState.SUBMITTED


async def test_e2e_recovering_with_no_order_at_broker_is_left_alone() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.RECOVERING)})
    db = _records_db([ENTRY_CMD], [_pos_row("RECOVERING", broker_order_id=None)])
    ex = _executor({})
    with _e2e(db) as mocks:
        await reconcile_position(PID, ex, session=sess)
        await _drain()
    assert _writes(db) == []
    # adopt lookup + accumulate lookup, both by client_order_id; no broker-id fallback
    assert [c.args for c in ex.get_order_state.await_args_list] == [(PID,), (PID,)]
    ex.get_order_state_by_broker_id.assert_not_awaited()
    assert sess.active_positions[PID].state == ORBPositionState.RECOVERING
    mocks["residual_stop"].assert_not_called()


async def test_e2e_exiting_to_closed_books_pnl_once() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.EXITING)},
                 session_stats={"consecutive_losses": 1})
    row = _pos_row("EXITING", stop_order_id="brk-stop")
    db = _records_db([ENTRY_CMD, STOP_CMD, EXIT_CMD], [row])
    ex = _executor({
        PID: _os("brk-entry", "filled", 100, "20.00", planned=100),
        STOP_CID: _os("brk-stop", "canceled", 0, None, planned=100),
        "exit-cid-aaaa": _os("brk-exit", "filled", 100, "21.00", planned=100),
    })
    with _e2e(db) as mocks:
        await reconcile_position(PID, ex, session=sess)
        await _drain()
        # second pass (e.g. a duplicate fill event): idempotent, no double booking
        await reconcile_position(PID, ex, session=sess)
        await _drain()
    closes = db.find(_CLOSE_SQL)
    assert len(closes) == 2
    assert closes[0].params == {"qty": 100, "entry": "20.00", "pnl": "100.00", "pid": PID}
    assert "WHERE id=:pid AND state NOT IN ('CLOSED','CANCELED','REJECTED')" in closes[0].sql
    releases = db.find("UPDATE orb_reservations SET state='RELEASED'")
    assert len(releases) == 2 and releases[0].params == {"pid": PID}
    assert releases[0].txn == closes[0].txn
    assert sess.active_positions[PID].state == ORBPositionState.CLOSED
    assert sess.realized_pnl == Decimal("100.00")
    assert sess.session_stats == {"consecutive_losses": 0, "gross_pnl": 10000, "eod": 1}
    # residual stop/target cancels fire on every close pass
    assert mocks["residual_stop"].call_count == 2
    mocks["residual_stop"].assert_called_with("brk-stop", SYM, "stop", ex)
    assert mocks["residual_target"].call_count == 2
    mocks["residual_target"].assert_called_with(PID, SYM, ex)


async def test_e2e_concurrent_closes_book_pnl_once() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.PROTECTED)})
    db = _records_db([ENTRY_CMD, STOP_CMD], [_pos_row("PROTECTED", stop_order_id="brk-stop")])
    ex = _executor({
        PID: _os("brk-entry", "filled", 100, "20.00", planned=100),
        STOP_CID: _os("brk-stop", "filled", 100, "19.00", planned=100),
    })
    with _e2e(db):
        await asyncio.gather(*(reconcile_position(PID, ex, session=sess) for _ in range(3)))
        await _drain()
    assert len(db.find(_CLOSE_SQL)) == 3
    assert sess.realized_pnl == Decimal("-100.00")
    assert sess.session_stats == {"gross_pnl": -10000, "stopped": 1, "losses": 1,
                                  "consecutive_losses": 1}


async def test_e2e_canceled_unfilled_entry_closes_with_zero_shares() -> None:
    """A TTL-cancelled entry with no fill is recorded CANCELED (qty 0), not a $0 CLOSED trade."""
    sess = _sess(active_positions={PID: _mem(ORBPositionState.SUBMITTED)})
    db = _records_db([ENTRY_CMD], [_pos_row("SUBMITTED")])
    ex = _executor({PID: _os("brk-entry", "canceled", 0, None, planned=100)})
    with _e2e(db) as mocks:
        await reconcile_position(PID, ex, session=sess)
        await _drain()
    close = db.one(_CLOSE_SQL)
    assert close.params == {"qty": 0, "entry": "0", "pnl": "0", "pid": PID}
    assert "WHEN :qty = 0 THEN 'CANCELED'" in close.sql
    assert sess.active_positions[PID].state == ORBPositionState.CANCELED
    assert sess.session_stats == {"gross_pnl": 0, "consecutive_losses": 0}
    assert sess.realized_pnl == 0
    mocks["residual_stop"].assert_not_called()  # no stop_order_id on the row
    mocks["residual_target"].assert_called_once_with(PID, SYM, ex)


@pytest.mark.parametrize("mem_state", [ORBPositionState.CANCELED, ORBPositionState.CLOSED])
async def test_e2e_terminal_in_memory_is_a_pnl_noop(mem_state: ORBPositionState) -> None:
    sess = _sess(active_positions={PID: _mem(mem_state)}, realized_pnl=Decimal("3"))
    db = _records_db([ENTRY_CMD, STOP_CMD], [_pos_row("CLOSED", stop_order_id="brk-stop")])
    ex = _executor({
        PID: _os("brk-entry", "filled", 100, "20.00", planned=100),
        STOP_CID: _os("brk-stop", "filled", 100, "19.00", planned=100),
    })
    with _e2e(db) as mocks:
        await reconcile_position(PID, ex, session=sess)
        await _drain()
    # the guarded UPDATE still runs (WHERE state NOT IN (terminal) makes it a DB no-op)
    assert len(db.find(_CLOSE_SQL)) == 1
    assert sess.active_positions[PID].state == mem_state
    assert sess.realized_pnl == Decimal("3") and sess.session_stats == {}
    mocks["residual_stop"].assert_called_once_with("brk-stop", SYM, "stop", ex)


async def test_e2e_partial_fill_schedules_one_grace_cancel_task() -> None:
    sess = _sess(active_positions={PID: _mem(ORBPositionState.SUBMITTED)})
    row = _pos_row("PROTECTED", stop_order_id="brk-stop")
    db = _records_db([ENTRY_CMD, STOP_CMD], [row])
    entry = _os("brk-entry", "partially_filled", 40, "20.00", planned=100)
    stop = _os("brk-stop", "held", 0, None, planned=100)
    ex = _executor({PID: entry, STOP_CID: stop}, {"brk-stop": stop})
    with _e2e(db):
        await reconcile_position(PID, ex, session=sess)
        await reconcile_position(PID, ex, session=sess)  # second pass: no second task
    try:
        assert sess.partial_entry_cancels == {PID}
        names = sorted(t.get_name() for t in sess.background_tasks)
        assert names == [f"orb-partial-protect-{SYM}"]
        # held leg = active stop, quantity persisted, but no PROTECTED (entry not terminal)
        qty = db.find("SET actual_quantity=:qty")
        assert len(qty) == 2 and qty[0].params == {"qty": 40, "entry": "20.00", "pid": PID}
        assert sess.active_positions[PID].state == ORBPositionState.SUBMITTED
        ex.cancel_order.assert_not_awaited()  # cancel happens after the 5 s grace
    finally:
        for t in list(sess.background_tasks):
            t.cancel()
        await _drain()
