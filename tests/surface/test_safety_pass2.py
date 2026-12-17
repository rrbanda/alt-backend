"""Safety pass 2: order statuses, 403 classification, entry gate (kill switch, halts, PDT,
position cap, buying power), loss-limit flatten, halt stream, intraday sweep, liveness,
and restart restore.

Unit tests only — no real DB or Alpaca API.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.execution.intents import (
    AccountState,
    ORBPosition,
    ORBPositionState,
    ORBSessionState,
    OrderState,
)


def _session(*positions: ORBPosition) -> ORBSessionState:
    s = ORBSessionState(session_id="sess-test", session_date=date(2026, 12, 7))
    for p in positions:
        s.active_positions[p.position_id] = p
    return s


def _pos(pid: str = "pid-1", sym: str = "AAPL", state=ORBPositionState.PROTECTED) -> ORBPosition:
    return ORBPosition(position_id=pid, symbol=sym, state=state, actual_quantity=10)


def _account(**kw) -> AccountState:
    base = dict(id="acct", account_number="PA1", equity=Decimal("100000"),
                cash=Decimal("100000"), buying_power=Decimal("200000"))
    base.update(kw)
    return AccountState(**base)


def _os(status: str, filled: int = 0, price: str | None = None, bid: str = "b1",
        replaced_by: str = "") -> OrderState:
    return OrderState(
        broker_order_id=bid, client_order_id="cid", status=status, filled_qty=filled,
        avg_price=Decimal(price) if price else None, planned_qty=10, replaced_by=replaced_by,
    )


def _http_error(status: int, message: str) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://paper-api.alpaca.markets/v2/orders")
    resp = httpx.Response(status, json={"code": 40310000, "message": message})
    return httpx.HTTPStatusError("err", request=req, response=resp)


def _db_factory(rows=None, scalar=None, results=None):
    def _result(r):
        res = MagicMock()
        res.mappings.return_value.all.return_value = r or []
        res.mappings.return_value.one_or_none.return_value = (r or [None])[0]
        return res

    db = MagicMock()
    if results is not None:
        db.execute = AsyncMock(side_effect=[_result(r) for r in results])
    else:
        db.execute = AsyncMock(return_value=_result(rows))
    db.scalar = AsyncMock(return_value=scalar)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=ctx)
    factory.begin = MagicMock(return_value=ctx)
    return factory, db


# ── Broker rejection classification ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("insufficient qty available for order (requested: 10, available: 0)", "INSUFFICIENT_QTY"),
        ("insufficient buying power", "INSUFFICIENT_BUYING_POWER"),
        ("trade denied due to pattern day trading protection", "PATTERN_DAY_TRADER"),
        ("asset AAPL is halted", "SYMBOL_HALTED"),
        ("something new", "BROKER_REJECTED"),
    ],
)
def test_classify_broker_rejection(message, expected):
    from app.orb_utilities import classify_broker_rejection

    assert classify_broker_rejection(_http_error(403, message)) == expected


def test_classify_broker_rejection_non_http():
    from app.orb_utilities import classify_broker_rejection

    assert classify_broker_rejection(RuntimeError("x")) == "BROKER_REJECTED"


# ── Order status recognition ──────────────────────────────────────────────────


def _cmd(cid: str, ctype: str) -> dict:
    return {"id": cid, "command_type": ctype, "payload": {}}


@pytest.mark.asyncio
async def test_replaced_stop_follows_replacement_and_counts_fills():
    from app.orb_fills import _accumulate_fill_data

    ex = AsyncMock()
    ex.get_order_state = AsyncMock(side_effect=lambda cid: {
        "entry": _os("filled", 10, "100", bid="e"),
        "stop": _os("replaced", 3, "99", bid="s1", replaced_by="s2"),
    }[cid])
    ex.get_order_state_by_broker_id = AsyncMock(return_value=_os("new", 0, bid="s2"))
    buy, _, sell, _, entries_done, active, active_id = await _accumulate_fill_data(
        [_cmd("entry", "ENTRY"), _cmd("stop", "STOP")], {}, ex
    )
    assert (buy, sell, entries_done) == (10, 3, True)
    assert active is True
    assert active_id == "s2"


@pytest.mark.asyncio
async def test_done_for_day_stop_is_not_active():
    from app.orb_fills import _accumulate_fill_data

    ex = AsyncMock()
    ex.get_order_state = AsyncMock(side_effect=lambda cid: {
        "entry": _os("filled", 10, "100", bid="e"),
        "stop": _os("done_for_day", bid="s"),
    }[cid])
    *_, active, _ = await _accumulate_fill_data(
        [_cmd("entry", "ENTRY"), _cmd("stop", "STOP")], {}, ex
    )
    assert active is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["stopped", "suspended", "held", "pending_replace"])
async def test_working_stop_statuses_are_active(status):
    from app.orb_fills import _accumulate_fill_data

    ex = AsyncMock()
    ex.get_order_state = AsyncMock(return_value=_os(status, bid="s"))
    *_, active, active_id = await _accumulate_fill_data([_cmd("stop", "STOP")], {}, ex)
    assert active is True
    assert active_id == "s"


@pytest.mark.asyncio
async def test_calculated_entry_is_terminal_and_counts_fill():
    from app.orb_fills import _accumulate_fill_data

    ex = AsyncMock()
    ex.get_order_state = AsyncMock(return_value=_os("calculated", 10, "100"))
    buy, cost, _, _, entries_done, _, _ = await _accumulate_fill_data(
        [_cmd("entry", "ENTRY")], {}, ex
    )
    assert (buy, cost, entries_done) == (10, Decimal("1000"), True)


# ── Stop 403 classification ───────────────────────────────────────────────────


async def _place_stop_raising(exc, sess):
    from app.orb_stops import _place_or_restore_stop

    ex = AsyncMock()
    ex.get_symbol_holding = AsyncMock(return_value=10)
    with patch("app.orb_stops._usable_stop_client_id", AsyncMock(return_value="cid")), \
         patch("app.orb_stops._submit_stop_and_persist", AsyncMock(side_effect=exc)), \
         patch("app.orb_stops.reconcile_position", MagicMock()) as recon, \
         patch("app.orb_stops._emergency_close", MagicMock()) as emerg, \
         patch("app.orb_stops.asyncio.create_task") as create_task:
        await _place_or_restore_stop(
            "pid-1", "AAPL", 10, 10, Decimal("100"), {"planned_stop_price": "99"},
            sess.active_positions, ex, session=sess,
        )
    return recon, emerg, create_task


@pytest.mark.asyncio
async def test_stop_403_insufficient_qty_reconciles_then_escalates():
    sess = _session(_pos())
    exc = _http_error(403, "insufficient qty available for order")
    for _ in range(3):
        recon, emerg, _ = await _place_stop_raising(exc, sess)
        assert recon.called and not emerg.called
    recon, emerg, _ = await _place_stop_raising(exc, sess)
    assert emerg.called and not recon.called
    assert sess.stop_forbidden_count["pid-1"] == 4


@pytest.mark.asyncio
async def test_stop_403_unknown_reason_escalates_immediately():
    sess = _session(_pos())
    recon, emerg, _ = await _place_stop_raising(_http_error(403, "account restricted"), sess)
    assert emerg.called and not recon.called


@pytest.mark.asyncio
async def test_stop_403_halted_marks_symbol_and_waits():
    sess = _session(_pos())
    exc = _http_error(403, "symbol is halted")
    recon, emerg, create_task = await _place_stop_raising(exc, sess)
    assert not recon.called and not emerg.called and not create_task.called
    assert "AAPL" in sess.suspected_halts


# ── Entry gate ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        (lambda s, a, k: None, None),
        (lambda s, a, k: k.update(entries_halted=True), "KILL_SWITCH"),
        (lambda s, a, k: k.update(flatten_requested=True), "KILL_SWITCH"),
        (lambda s, a, k: s.halted_symbols.add("AAPL"), "SYMBOL_HALTED"),
        (lambda s, a, k: a.update(trading_blocked=True), "ACCOUNT_BLOCKED"),
        (lambda s, a, k: a.update(equity=Decimal("20000"), daytrade_count=3), "PDT_PROTECTION"),
        (lambda s, a, k: a.update(equity=Decimal("30000"), daytrade_count=5), None),
        (lambda s, a, k: setattr(s, "entries_halt_reason", "DAILY_LOSS_LIMIT_FLATTEN"),
         "DAILY_LOSS_LIMIT_FLATTEN"),
    ],
)
async def test_check_entry_allowed(setup, expected):
    from app import orb_risk

    sess = _session()
    acct_kw: dict = {}
    ks_kw: dict = {}
    setup(sess, acct_kw, ks_kw)
    ks = AsyncMock(return_value=orb_risk.KillSwitch(**ks_kw))
    with patch.object(orb_risk, "read_kill_switch", ks):
        assert await orb_risk.check_entry_allowed("AAPL", _account(**acct_kw), sess) == expected


@pytest.mark.asyncio
async def test_check_entry_allowed_max_positions():
    from app import orb_risk

    sess = _session(*[_pos(f"p{i}", f"S{i}") for i in range(20)])
    with patch.object(orb_risk, "read_kill_switch", AsyncMock(return_value=orb_risk.KillSwitch())):
        assert await orb_risk.check_entry_allowed("AAPL", _account(), sess) == "MAX_OPEN_POSITIONS"


@pytest.mark.asyncio
async def test_kill_switch_fails_closed_on_db_error():
    from app import orb_risk

    orb_risk._reset_kill_cache()
    factory = MagicMock(side_effect=RuntimeError("db down"))
    with patch.object(orb_risk, "_sessions", factory):
        ks = await orb_risk.read_kill_switch(max_age=0)
    assert ks.entries_halted is True
    assert ks.flatten_requested is False


@pytest.mark.asyncio
async def test_kill_switch_reads_row():
    from app import orb_risk

    orb_risk._reset_kill_cache()
    factory, _ = _db_factory(rows=[{"entries_halted": False, "flatten_requested": True,
                                    "reason": "operator"}])
    with patch.object(orb_risk, "_sessions", factory):
        ks = await orb_risk.read_kill_switch(max_age=0)
    orb_risk._reset_kill_cache()
    assert ks == orb_risk.KillSwitch(
        entries_halted=False, flatten_requested=True, reason="operator"
    )


@pytest.mark.asyncio
async def test_allocation_rejects_at_position_cap():
    from app import orb_entry

    factory, db = _db_factory(rows=[], scalar=20)
    alloc = MagicMock(quantity=10, binding_constraint="risk")
    with patch.object(orb_entry, "_query_live_exposure", AsyncMock(return_value=(0, 0, 0))), \
         patch.object(orb_entry.orb_portfolio, "allocate", return_value=alloc), \
         patch.object(orb_entry, "_persist_signal_rejection", AsyncMock()) as rej:
        out = await orb_entry._compute_entry_allocation(
            db, "sess-test", "AAPL", Decimal("100"), Decimal("99"), {"or_volume": 1000},
            _account(), Decimal("100"), datetime.now(UTC), _session(),
        )
    assert out is None
    assert rej.call_args[0][-1] == "MAX_OPEN_POSITIONS"


@pytest.mark.asyncio
async def test_allocation_rejects_insufficient_buying_power():
    from app import orb_entry

    factory, db = _db_factory(rows=[], scalar=0)
    alloc = MagicMock(quantity=100, binding_constraint="risk")
    with patch.object(orb_entry, "_query_live_exposure", AsyncMock(return_value=(0, 0, 0))), \
         patch.object(orb_entry.orb_portfolio, "allocate", return_value=alloc), \
         patch.object(orb_entry, "_persist_signal_rejection", AsyncMock()) as rej:
        out = await orb_entry._compute_entry_allocation(
            db, "sess-test", "AAPL", Decimal("100"), Decimal("99"), {"or_volume": 1000},
            _account(buying_power=Decimal("5000")), Decimal("100"), datetime.now(UTC), _session(),
        )
    assert out is None
    assert rej.call_args[0][-1] == "INSUFFICIENT_BUYING_POWER"


# ── Loss limit and flatten ────────────────────────────────────────────────────


async def _tick(sess, broker_positions, ks=None):
    from app import orb_risk

    ex = AsyncMock()
    ex.get_all_positions = AsyncMock(return_value=broker_positions)
    ks_mock = AsyncMock(return_value=ks or orb_risk.KillSwitch())
    with patch.object(orb_risk, "read_kill_switch", ks_mock), \
         patch.object(orb_risk, "flatten_session", AsyncMock()) as flat:
        await orb_risk.risk_tick(ex, sess)
    return flat


@pytest.mark.asyncio
async def test_unrealized_loss_breach_flattens():
    sess = _session(_pos())
    sess.realized_pnl = Decimal("-200")
    flat = await _tick(sess, [{"symbol": "AAPL", "unrealized_pl": "-350"},
                              {"symbol": "MSFT", "unrealized_pl": "-9999"}])
    assert sess.unrealized_pnl == Decimal("-350")  # non-ORB holdings excluded
    flat.assert_awaited_once()
    assert flat.call_args[0][2] == "DAILY_LOSS_LIMIT_FLATTEN"


@pytest.mark.asyncio
async def test_no_breach_no_flatten():
    sess = _session(_pos())
    flat = await _tick(sess, [{"symbol": "AAPL", "unrealized_pl": "-100"}])
    flat.assert_not_awaited()


@pytest.mark.asyncio
async def test_kill_switch_flatten_and_throttle():
    from app import orb_risk

    sess = _session(_pos())
    ks = orb_risk.KillSwitch(flatten_requested=True, reason="manual")
    flat = await _tick(sess, [{"symbol": "AAPL", "unrealized_pl": "0"}], ks)
    assert flat.call_args[0][2].startswith("KILL_SWITCH_FLATTEN")
    sess.last_flatten_at = datetime.now(UTC)
    flat = await _tick(sess, [{"symbol": "AAPL", "unrealized_pl": "0"}], ks)
    flat.assert_not_awaited()
    sess.last_flatten_at = datetime.now(UTC) - timedelta(seconds=61)
    flat = await _tick(sess, [{"symbol": "AAPL", "unrealized_pl": "0"}], ks)
    flat.assert_awaited_once()


@pytest.mark.asyncio
async def test_breach_without_exposure_blocks_entries_only():
    sess = _session()
    sess.realized_pnl = Decimal("-600")
    flat = await _tick(sess, [])
    flat.assert_not_awaited()
    assert sess.entries_halt_reason == "DAILY_LOSS_LIMIT_FLATTEN"
    assert sess.new_entries_open is False


@pytest.mark.asyncio
async def test_flatten_session_blocks_and_liquidates():
    from app import orb_risk

    sess = _session(_pos())
    pending = MagicMock()
    sess.pending_confirmations["TSLA"] = pending
    with patch("app.orb_eod.eod_liquidation", AsyncMock()) as liq:
        await orb_risk.flatten_session(AsyncMock(), sess, "DAILY_LOSS_LIMIT_FLATTEN")
    liq.assert_awaited_once()
    assert liq.call_args.kwargs["session"] is sess
    assert sess.new_entries_open is False
    assert sess.entries_halt_reason == "DAILY_LOSS_LIMIT_FLATTEN"
    pending.cancel.assert_called_once()
    assert sess.last_flatten_at is not None


@pytest.mark.asyncio
async def test_process_breakout_uses_unrealized_in_loss_check():
    from app import orb_entry

    sess = _session()
    sess.realized_pnl = Decimal("-100")
    sess.unrealized_pnl = Decimal("-450")
    cand = {"symbol": "AAPL", "entry_limit": Decimal("100")}
    with patch.object(orb_entry, "_check_symbol_exclusion", AsyncMock(return_value=True)), \
         patch.object(orb_entry, "_check_entry_preconditions", return_value=None), \
         patch.object(orb_entry, "_persist_signal_rejection", AsyncMock()) as rej, \
         patch.object(orb_entry, "_fetch_and_classify_quote", AsyncMock()) as quote:
        await orb_entry.process_breakout_signal(
            "sess-test", cand, Decimal("101"), datetime.now(UTC), datetime.now(UTC),
            _account(), AsyncMock(), datetime.now(UTC), datetime.now(UTC), session=sess,
        )
    assert rej.call_args[0][-1] == "DAILY_LOSS_LIMIT_REACHED"
    quote.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_breakout_blocked_by_kill_switch():
    from app import orb_entry

    sess = _session()
    cand = {"symbol": "AAPL", "entry_limit": Decimal("100")}
    with patch.object(orb_entry, "_check_symbol_exclusion", AsyncMock(return_value=True)), \
         patch.object(orb_entry, "_check_entry_preconditions", return_value=None), \
         patch.object(orb_entry, "check_entry_allowed", AsyncMock(return_value="KILL_SWITCH")), \
         patch.object(orb_entry, "_persist_signal_rejection", AsyncMock()) as rej, \
         patch.object(orb_entry, "_fetch_and_classify_quote", AsyncMock()) as quote:
        await orb_entry.process_breakout_signal(
            "sess-test", cand, Decimal("101"), datetime.now(UTC), datetime.now(UTC),
            _account(), AsyncMock(), datetime.now(UTC), datetime.now(UTC), session=sess,
        )
    assert rej.call_args[0][-1] == "KILL_SWITCH"
    quote.assert_not_awaited()


# ── Halts ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_trading_status_halt_and_resume_reconciles():
    from app import orb_risk

    sess = _session(_pos())
    await orb_risk.on_trading_status("AAPL", "H", sess, AsyncMock())
    assert orb_risk.is_halted(sess, "AAPL")
    with patch("app.orb_monitor.reconcile_position", AsyncMock()) as recon:
        await orb_risk.on_trading_status("AAPL", "T", sess, AsyncMock())
        await asyncio.sleep(0)
    assert not orb_risk.is_halted(sess, "AAPL")
    recon.assert_awaited_once()


def test_suspected_halt_expires():
    from app import orb_risk

    sess = _session()
    orb_risk.mark_suspected_halt(sess, "AAPL")
    assert orb_risk.is_halted(sess, "AAPL")
    sess.suspected_halts["AAPL"] = datetime.now(UTC) - timedelta(minutes=6)
    assert not orb_risk.is_halted(sess, "AAPL")


@pytest.mark.asyncio
async def test_breakout_handler_ignores_halted_symbol():
    from app import orb_entry

    sess = _session()
    sess.candidates = [{"symbol": "AAPL"}]
    sess.halted_symbols.add("AAPL")
    ctx = MagicMock(session=sess, is_finalized=MagicMock(return_value=True))
    evt = MagicMock(symbol="AAPL")
    await orb_entry.on_breakout_handler(evt, ctx)
    assert sess.pending_confirmations == {}


def _stream(on_status):
    from app.brokers.orb_stream import ORBStream

    return ORBStream(["AAPL"], "k", "s", on_breakout=AsyncMock(), on_status=on_status)


@pytest.mark.asyncio
async def test_stream_dispatches_status_messages():
    cb = AsyncMock()
    st = _stream(cb)
    await st._handle_messages(json.dumps([{"T": "s", "S": "AAPL", "sc": "H", "sm": "Halt"}]))
    cb.assert_awaited_once_with("AAPL", "H")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "available"),
    [
        ({"T": "subscription", "trades": ["AAPL"], "statuses": ["AAPL"]}, True),
        ({"T": "subscription", "trades": ["AAPL"], "statuses": []}, False),
        ({"T": "error", "code": 405, "msg": "symbol limit exceeded"}, False),
    ],
)
async def test_stream_status_subscription_reply(reply, available):
    st = _stream(AsyncMock())
    st._status_sub_pending = True
    await st._handle_messages(json.dumps([reply]))
    assert st.status_feed_available is available


@pytest.mark.asyncio
async def test_emergency_close_waits_while_halted():
    from app import orb_stops

    sess = _session(_pos())
    sess.halted_symbols.add("AAPL")
    sleeps: list[float] = []

    async def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) == 2:
            assert not ex.submit_exit.await_count       # nothing sold while halted
            sess.halted_symbols.discard("AAPL")

    factory, _ = _db_factory()
    ex = AsyncMock()
    ex.get_symbol_holding = AsyncMock(return_value=10)
    ex.get_order_state = AsyncMock(return_value=None)
    with patch.object(orb_stops, "_sessions", factory), \
         patch.object(orb_stops.asyncio, "sleep", fake_sleep), \
         patch.object(orb_stops.asyncio, "create_task", MagicMock()), \
         patch.object(orb_stops, "reconcile_position", MagicMock()):
        await orb_stops._emergency_close("pid-1", "AAPL", 10, ex, session=sess)
    assert sleeps[:2] == [orb_stops._HALT_POLL_SECONDS] * 2
    assert sleeps[2] == 1  # first retry backoff begins only after the halt lifts
    ex.submit_exit.assert_awaited_once()             # sold once the halt lifted
    assert ex.submit_exit.await_args.args[0].quantity == 10


# ── Intraday sweep ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_intraday_sweep_only_touches_orb_symbols():
    from app import orb_risk

    sess = _session()
    rows = [
        {"id": "p-closed", "symbol": "AAPL", "state": "CLOSED", "actual_quantity": 10},
        {"id": "p-live", "symbol": "TSLA", "state": "PROTECTED", "actual_quantity": 5},
        {"id": "p-short", "symbol": "NVDA", "state": "CLOSED", "actual_quantity": 5},
    ]
    factory, _ = _db_factory(rows=rows)
    ex = AsyncMock()
    ex.get_all_positions = AsyncMock(return_value=[
        {"symbol": "AAPL", "qty": "10"},   # ORB row terminal but shares remain → close
        {"symbol": "MSFT", "qty": "50"},   # never traded by ORB → untouched
        {"symbol": "NVDA", "qty": "-5"},   # accidental short → cover
    ])                                     # TSLA missing at broker → reconcile
    ex.get_all_orders = AsyncMock(return_value=[
        {"id": "o-aapl", "symbol": "AAPL", "side": "sell"},
        {"id": "o-tsla", "symbol": "TSLA", "side": "sell"},
        {"id": "o-msft", "symbol": "MSFT", "side": "sell"},
    ])
    ex.get_order_state = AsyncMock(return_value=None)
    with patch.object(orb_risk, "_sessions", factory), \
         patch("app.orb_monitor.reconcile_position", AsyncMock()) as recon:
        await orb_risk.intraday_sweep(ex, sess)

    assert sorted(c.args[0] for c in ex.close_position.await_args_list) == ["AAPL", "NVDA"]
    ex.cancel_order.assert_awaited_once_with("o-aapl")
    recon.assert_awaited_once()
    assert recon.call_args[0][0] == "p-live"

    ex.close_position.reset_mock()
    with patch.object(orb_risk, "_sessions", factory), \
         patch("app.orb_monitor.reconcile_position", AsyncMock()):
        await orb_risk.intraday_sweep(ex, sess)
    ex.close_position.assert_not_awaited()  # one close attempt per symbol per session


@pytest.mark.asyncio
async def test_prior_residuals_orphan_sweep_runs_without_residual_rows():
    from app import orb_cleanup

    factory, _ = _db_factory(results=[
        [],  # no prior-session residual rows
        [{"symbol": "AAPL", "active": False}, {"symbol": "TSLA", "active": True}],
    ])
    ex = AsyncMock()
    ex.get_all_positions = AsyncMock(return_value=[
        {"symbol": "AAPL", "qty": "-3"}, {"symbol": "TSLA", "qty": "5"},
        {"symbol": "MSFT", "qty": "50"},
    ])
    with patch.object(orb_cleanup, "_sessions", factory):
        await orb_cleanup._close_prior_session_residuals(ex, date(2026, 12, 7))
    ex.close_position.assert_awaited_once_with("AAPL")
    ex.submit_exit.assert_not_awaited()


# ── Liveness ──────────────────────────────────────────────────────────────────


def test_worker_health_status():
    from app import orb_worker

    with patch.object(orb_worker, "_session", None):
        assert orb_worker._worker_health_status() == "idle"
    sess = _session()
    with patch.object(orb_worker, "_session", sess):
        assert orb_worker._worker_health_status() == "session_starting"
        sess.last_recon_at = datetime.now(UTC)
        assert orb_worker._worker_health_status() == "session_ok"
        sess.last_recon_at = datetime.now(UTC) - timedelta(seconds=180)
        assert orb_worker._worker_health_status() is None


@pytest.mark.asyncio
async def test_health_heartbeat_writes_only_when_healthy(tmp_path: Path):
    from app import orb_worker

    path = tmp_path / "runtime-health"

    async def stop(_):
        raise asyncio.CancelledError

    with patch.object(orb_worker, "_session", None), \
         patch.object(orb_worker.asyncio, "sleep", stop), \
         pytest.raises(asyncio.CancelledError):
        await orb_worker._health_heartbeat(path)
    assert path.read_text().strip().endswith("idle")

    path.unlink()
    sess = _session()
    sess.last_recon_at = datetime.now(UTC) - timedelta(seconds=500)
    with patch.object(orb_worker, "_session", sess), \
         patch.object(orb_worker.asyncio, "sleep", stop), \
         pytest.raises(asyncio.CancelledError):
        await orb_worker._health_heartbeat(path)
    assert not path.exists()


def test_liveness_probe_fails_when_file_missing():
    text = Path("kube/services.yaml").read_text()
    probe = text.split("p = '/tmp/runtime-health'")[1].split("initialDelaySeconds")[0]
    assert "exit(1)" in probe.split("os.path.exists(p)")[1].splitlines()[1]


# ── Restart restore ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_restore_rearm_count_and_prior_close():
    from app import orb_restore

    cand_rows = [{"symbol": "AAPL", "asset_id": "a", "or_open": 1, "or_high": 2, "or_low": 1,
                  "or_close": 2, "or_volume": 10, "rvol": 3, "rvol_rank": 1, "is_bullish": True,
                  "atr14": 1, "entry_limit": 2.1, "stop_reference": 1, "prior_close": 1.5,
                  "universe_source": "scan"}]
    pos_rows = [
        {"symbol": "AAPL", "broker_order_id": "b0", "state": "CANCELED", "actual_quantity": 0,
         "stop_order_id": None, "id": "p0", "actual_avg_entry": None, "actual_stop_price": None},
        {"symbol": "AAPL", "broker_order_id": None, "state": "RESERVED", "actual_quantity": 0,
         "stop_order_id": None, "id": "p1", "actual_avg_entry": None, "actual_stop_price": None},
    ]
    factory, _ = _db_factory(results=[cand_rows, pos_rows, []])
    sess = _session()
    with patch.object(orb_restore, "_sessions", factory):
        await orb_restore._restore_session_state_from_db("sess-test", session=sess)
    assert sess.candidates[0]["prior_close"] == Decimal("1.5")
    assert sess.session_rearm_count["AAPL"] == 2


@pytest.mark.asyncio
async def test_restart_rearms_ttl_for_unfilled_bracket_with_retest_ttl():
    from app import orb_restore
    from app.research import alt_orb

    rows = [{"id": "pid-1", "symbol": "AAPL", "broker_order_id": "b1", "stop_order_id": None,
             "state": "PROTECTED", "actual_quantity": 0, "is_retest": True,
             "submitted_at": datetime.now(UTC) - timedelta(seconds=100)}]
    factory, _ = _db_factory(rows=rows)
    ex = AsyncMock()
    ex.get_order_state_by_broker_id = AsyncMock(return_value=_os("accepted"))
    sess = _session()
    with patch.object(orb_restore, "_sessions", factory), \
         patch.object(orb_restore, "_cancel_if_unfilled", AsyncMock()) as ttl_cancel:
        await orb_restore._reconcile_broker_state(ex, "sess-test", session=sess)
        await asyncio.sleep(0)
    retest = int(alt_orb.RULE_MANIFEST["entry_retest_ttl_seconds"][0])
    ttl = ttl_cancel.call_args.kwargs["ttl"]
    assert retest - 102 <= ttl <= retest - 99


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [True, False])
async def test_restart_resolves_reserved_rows(found):
    from app import orb_restore

    rows = [{"id": "pid-1", "symbol": "AAPL", "broker_order_id": None, "stop_order_id": None,
             "state": "RESERVED", "actual_quantity": 0, "is_retest": False, "submitted_at": None}]
    factory, db = _db_factory(rows=rows)
    ex = AsyncMock()
    ex.get_order_state = AsyncMock(return_value=_os("new", bid="b9") if found else None)
    sess = _session(_pos(state=ORBPositionState.RESERVED))
    with patch.object(orb_restore, "_sessions", factory), \
         patch("app.orb_monitor.reconcile_position", AsyncMock()) as recon:
        await orb_restore._reconcile_broker_state(ex, "sess-test", session=sess)
    sql = " ".join(str(c.args[0]) for c in db.execute.await_args_list)
    if found:
        assert "RECOVERING" in sql
        assert sess.active_positions["pid-1"].state == ORBPositionState.RECOVERING
        recon.assert_awaited_once()
    else:
        assert "CANCELED" in sql and "RELEASED" in sql
        assert sess.active_positions["pid-1"].state == ORBPositionState.CANCELED
        recon.assert_not_awaited()
