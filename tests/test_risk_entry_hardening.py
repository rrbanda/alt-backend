"""Risk-control, sizing and entry/restart regressions (domain audit, 2026-12-16).

Each test pins a failure mode in which the strategy could trade wrongly: a limit that
silently stops working, an entry sent after a kill switch, a duplicate entry after a
restart, an opening range built from partial data, an exit failure that leaves shares
without a stop.
"""
from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app import orb_eod, orb_monitor, orb_restore, orb_risk, orb_signal
from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState


def _sess(*positions: ORBPosition) -> ORBSessionState:
    s = ORBSessionState(session_id="sid-1", session_date=date(2026, 12, 16))
    for p in positions:
        s.active_positions[p.position_id] = p
    return s


def _pos(pid="p1", sym="NVDA", state=ORBPositionState.PROTECTED) -> ORBPosition:
    return ORBPosition(position_id=pid, symbol=sym, state=state, session_id="sid-1")


def _db_factory(rows=None):
    db = MagicMock()
    result = MagicMock()
    result.mappings.return_value.all.return_value = rows or []
    result.mappings.return_value.one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)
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


def _sql(db) -> list[str]:
    return [str(c.args[0]) for c in db.execute.call_args_list]


# ── R1: a failed EOD/flatten exit must restore stop protection ─────────────────────


async def test_failed_exit_reverts_to_protected_and_reconciles():
    pos = _pos()
    pos.eod_exit_attempted = True
    sess = _sess(pos)
    factory, db = _db_factory()
    executor = AsyncMock()
    executor.submit_exit.side_effect = RuntimeError("503")
    recon = AsyncMock()
    with patch.object(orb_monitor, "_sessions", factory), \
         patch("app.orb_stops.usable_client_id", AsyncMock(return_value="exit-id")), \
         patch.object(orb_monitor, "reconcile_position", recon):
        await orb_monitor._eod_submit_market_exit("p1", "NVDA", 10, executor, sess)
        import asyncio
        await asyncio.sleep(0)
    assert any("SET state='PROTECTED'" in q and "state='EXITING'" in q for q in _sql(db))
    assert pos.eod_exit_attempted is False          # reconcile may re-place the stop
    assert pos.state == ORBPositionState.PROTECTED
    recon.assert_awaited()


async def test_flatten_keeps_liquidating_until_flat(monkeypatch):
    sess = _sess(_pos())
    monkeypatch.setattr(orb_risk, "FLATTEN_RETRY_SECONDS", 0)
    still = AsyncMock(side_effect=[[("p1", "NVDA", 10)], []])
    liq = AsyncMock()
    with patch.object(orb_eod, "_still_held_positions", still), \
         patch.object(orb_eod, "eod_liquidation", liq):
        await orb_risk._flatten_until_flat(AsyncMock(), sess)
    assert liq.await_count == 1 and still.await_count == 2


# ── R2: last gate right before the broker ─────────────────────────────────────────


@pytest.mark.parametrize("setup,reason", [
    (lambda s: setattr(s, "entries_halt_reason", "DAILY_LOSS_LIMIT_FLATTEN"),
     "DAILY_LOSS_LIMIT_FLATTEN"),
    (lambda s: setattr(s, "new_entries_open", False), "ENTRY_WINDOW_CLOSED"),
    (lambda s: setattr(s, "risk_degraded_reason", "RISK_DATA_STALE"), "RISK_DATA_STALE"),
])
def test_last_gate_reasons_are_checked_in_source(setup, reason):
    from app import orb_entry

    src = inspect.getsource(orb_entry.process_breakout_signal)
    gate = src.index("_late_block = (")
    submit = src.index("await _submit_bracket_with_recovery(")
    assert gate < submit
    body = src[gate:submit]
    for needle in ("trading_fenced()", "sess.entries_halt_reason",
                   "entry_blocking_degraded_reason(sess, entering_position_id=position_id)",
                   "new_entries_open", "read_kill_switch(max_age=0)", "is_halted(sess, sym)"):
        assert needle in body


async def test_abort_before_submit_cancels_row_and_frees_symbol():
    from app import orb_entry

    pos = _pos(state=ORBPositionState.RESERVED)
    sess = _sess(pos)
    sess.session_entries.add("NVDA")
    factory, db = _db_factory()
    with patch.object(orb_entry, "_sessions", factory):
        await orb_entry._abort_entry_before_submit("p1", "NVDA", "KILL_SWITCH", sess)
    assert pos.state == ORBPositionState.CANCELED
    assert "NVDA" not in sess.session_entries
    assert sess.session_rearm_count["NVDA"] == 1      # next signal gets a fresh position id
    assert any("orb_reservations" in q and "RELEASED" in q for q in _sql(db))


def test_lock_loss_fences_entries(monkeypatch):
    monkeypatch.setattr(orb_risk, "_trading_fenced", False)
    assert orb_risk.trading_fenced() is False
    orb_risk.fence_trading()
    assert orb_risk.trading_fenced() is True
    src = inspect.getsource(__import__("app.orb_worker", fromlist=["main"]).main)
    assert src.index("fence_trading()") < src.index("trading.cancel()")


# ── R3: risk inputs failing must not silently disable the loss limit ──────────────


async def test_unrealized_failure_still_evaluates_realized_loss(monkeypatch):
    sess = _sess(_pos())
    sess.realized_pnl = Decimal("-600")
    monkeypatch.setattr(orb_signal.settings, "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", "500")
    flatten = AsyncMock()
    with patch.object(orb_risk, "read_kill_switch", AsyncMock(return_value=orb_risk.KillSwitch())), \
         patch.object(orb_risk, "_refresh_unrealized", AsyncMock(side_effect=RuntimeError("503"))), \
         patch.object(orb_risk, "flatten_session", flatten), \
         patch("app.alerting.notify", AsyncMock()):
        await orb_risk.risk_tick(AsyncMock(), sess)
    flatten.assert_awaited_once()
    assert sess.risk_degraded_reason == "RISK_DATA_STALE"   # never refreshed → stale


async def test_stale_risk_data_blocks_entries_and_recovers():
    sess = _sess(_pos())                    # an open position: its unrealized P&L is unknown
    ok = orb_risk.KillSwitch()
    with patch.object(orb_risk, "read_kill_switch", AsyncMock(return_value=ok)), \
         patch("app.alerting.notify", AsyncMock()):
        sess.unrealized_fresh_at = datetime.now(UTC) - timedelta(seconds=120)
        with patch.object(orb_risk, "_refresh_unrealized", AsyncMock(side_effect=OSError())):
            await orb_risk.risk_tick(AsyncMock(), sess)
        assert sess.risk_degraded_reason == "RISK_DATA_STALE"
        with patch.object(orb_risk, "is_macro_blackout_day", lambda _d: None):
            assert await orb_risk.check_entry_allowed("NVDA", MagicMock(), sess) == "RISK_DATA_STALE"
        with patch.object(orb_risk, "_refresh_unrealized", AsyncMock(return_value=[])):
            await orb_risk.risk_tick(AsyncMock(), sess)
        assert sess.risk_degraded_reason == ""


async def test_brief_refresh_failure_with_fresh_data_does_not_block():
    sess = _sess()
    sess.unrealized_fresh_at = datetime.now(UTC)
    with patch.object(orb_risk, "read_kill_switch", AsyncMock(return_value=orb_risk.KillSwitch())), \
         patch.object(orb_risk, "_refresh_unrealized", AsyncMock(side_effect=OSError())):
        await orb_risk.risk_tick(AsyncMock(), sess)
    assert sess.risk_degraded_reason == ""


async def test_stale_unrealized_is_not_double_counted_with_realized(monkeypatch):
    """A stop filled while the refresh was failing: the loss is now in realized AND still
    in the stale unrealized figure. Counting both triggered a false, sticky flatten."""
    sess = _sess(_pos())
    sess.realized_pnl = Decimal("-300")
    sess.unrealized_pnl = Decimal("-300")          # stale: the same loss, pre-fill
    sess.unrealized_fresh_at = datetime.now(UTC)
    monkeypatch.setattr(orb_signal.settings, "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", "500")
    flatten = AsyncMock()
    with patch.object(orb_risk, "read_kill_switch", AsyncMock(return_value=orb_risk.KillSwitch())), \
         patch.object(orb_risk, "_refresh_unrealized", AsyncMock(side_effect=OSError())), \
         patch.object(orb_risk, "flatten_session", flatten):
        await orb_risk.risk_tick(AsyncMock(), sess)
    flatten.assert_not_awaited()


async def test_degraded_reasons_clear_independently():
    sess = _sess()
    with patch("app.alerting.notify", AsyncMock()):
        await orb_risk._set_risk_degraded(sess, "RISK_DATA_STALE")
        await orb_risk._set_risk_degraded(sess, "RISK_MONITOR_FAILING")
    orb_risk._clear_risk_degraded(sess, "RISK_MONITOR_FAILING")
    assert sess.risk_degraded_reason == "RISK_DATA_STALE"     # still blocked
    orb_risk._clear_risk_degraded(sess, "RISK_DATA_STALE")
    assert sess.risk_degraded_reason == ""


async def test_repeated_risk_tick_failures_block_entries(monkeypatch):
    sess = _sess()
    monkeypatch.setattr(orb_risk, "RISK_TICK_SECONDS", 0)
    calls = {"n": 0}

    async def _tick(*_a):
        calls["n"] += 1
        if calls["n"] >= 4:
            raise orb_risk.asyncio.CancelledError
        raise RuntimeError("db down")

    with patch.object(orb_risk, "risk_tick", _tick), patch("app.alerting.notify", AsyncMock()):
        await orb_risk.risk_monitor_loop(AsyncMock(), sess)
    assert sess.risk_degraded_reason == "RISK_MONITOR_FAILING"


# ── R4: a missed resume message must not park an emergency close for an hour ──────


def _trade(ts: datetime, price="101"):
    return {"p": price, "t": ts.isoformat().replace("+00:00", "Z")}


async def test_post_halt_trade_clears_a_stale_halt():
    sess = _sess()
    start = datetime.now(UTC) - timedelta(minutes=5)
    sess.halted_symbols.add("NVDA")
    sess.halt_started_at["NVDA"] = start
    ex = AsyncMock()
    ex.get_latest_trade.return_value = _trade(start + timedelta(minutes=4))
    assert await orb_risk.halt_lifted_by_trading(sess, "NVDA", ex) is True
    assert not orb_risk.is_halted(sess, "NVDA")


async def test_last_pre_halt_print_does_not_clear_the_halt():
    """The last print before the halt stays 'fresh' for a minute; treating it as a resume
    sent the emergency sell into the halt and exhausted its retries."""
    sess = _sess()
    start = datetime.now(UTC) - timedelta(seconds=30)
    sess.suspected_halts["NVDA"] = start
    ex = AsyncMock()
    ex.get_latest_trade.return_value = _trade(start - timedelta(seconds=3))
    assert await orb_risk.halt_lifted_by_trading(sess, "NVDA", ex) is False
    assert orb_risk.is_halted(sess, "NVDA")


async def test_halt_with_unknown_start_is_not_cleared_by_a_print():
    sess = _sess()
    sess.halted_symbols.add("NVDA")
    ex = AsyncMock()
    ex.get_latest_trade.return_value = _trade(datetime.now(UTC))
    assert await orb_risk.halt_lifted_by_trading(sess, "NVDA", ex) is False


async def test_status_feed_halt_records_its_start():
    sess = _sess()
    code = next(iter(orb_risk.HALT_STATUS_CODES))
    await orb_risk.on_trading_status("NVDA", code, sess, AsyncMock())
    assert "NVDA" in sess.halt_started_at


# ── R5: a malformed loss limit must not fail open ─────────────────────────────────


@pytest.mark.parametrize("bad", ["5OO", "-100", "0", "abc", "NaN"])
def test_malformed_daily_loss_limit_refuses_to_start(bad):
    from app.config import Settings

    with pytest.raises(ValueError, match="ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD"):
        Settings(ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD=bad)


@pytest.mark.parametrize("good,expected", [("500", "500"), ("none", "NONE"), (" 250.5 ", "250.5")])
def test_valid_daily_loss_limit_is_accepted(good, expected):
    from app.config import Settings

    assert Settings(ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD=good).ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD == expected


def test_misconfigured_limit_blocks_entries_but_does_not_flatten(monkeypatch):
    monkeypatch.setattr(orb_signal.settings, "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", "garbage")
    assert orb_signal._check_daily_loss_limit(Decimal("0")) == "DAILY_LOSS_LIMIT_MISCONFIGURED"
    assert orb_risk.daily_loss_breached(_sess()) is False


# ── R6: a missing fill price must not book P&L 0 ─────────────────────────────────


def test_pnl_fallback_uses_stop_for_missing_exit():
    row = {"planned_entry_price": "100", "planned_stop_price": "95"}
    entry, exit_ = orb_monitor._pnl_fallback_prices(row, Decimal("100.10"), Decimal("0"))
    assert (entry, exit_) == (Decimal("100.10"), Decimal("95"))


def test_pnl_fallback_uses_plan_for_missing_entry():
    row = {"planned_entry_price": "100", "actual_stop_price": "97"}
    entry, exit_ = orb_monitor._pnl_fallback_prices(row, Decimal("0"), Decimal("98"))
    assert (entry, exit_) == (Decimal("100"), Decimal("98"))


# ── R7: a missing controls row fails closed ──────────────────────────────────────


async def test_missing_kill_switch_row_blocks_entries():
    factory, _ = _db_factory()
    orb_risk._reset_kill_cache()
    with patch.object(orb_risk, "_sessions", factory):
        ks = await orb_risk.read_kill_switch(max_age=0)
    orb_risk._reset_kill_cache()
    assert ks.entries_halted and ks.reason == "KILL_SWITCH_ROW_MISSING"
    assert not ks.flatten_requested                 # entries only; positions still managed


# ── Entry pricing and sizing ─────────────────────────────────────────────────────


def test_etf_market_order_sized_above_last_print():
    # entry_limit 738.00 (OR high 737.75 + 0.25 buffer); last 740 → can fill ~740.25
    assert orb_signal._worst_entry_price(
        Decimal("738.00"), Decimal("737.75"), True, Decimal("740.00")) == Decimal("740.25")
    assert orb_signal._worst_entry_price(
        Decimal("738.00"), Decimal("737.75"), True, Decimal("737.00")) == Decimal("738.00")


def test_limit_order_worst_fill_is_the_limit():
    assert orb_signal._worst_entry_price(
        Decimal("100"), Decimal("99.75"), False, Decimal("108")) == Decimal("100")


def test_live_candidates_carry_etf_flag_like_restored_ones():
    from app import orb_or_collection

    src = inspect.getsource(orb_or_collection)
    assert '"is_etf_floor": bool(u.get("is_etf_floor"))' in src


def test_cash_constraint_deducts_all_working_entries():
    from app import orb_entry

    src = inspect.getsource(orb_entry._compute_entry_allocation)
    assert "state IN ('RESERVED','SUBMITTED','RECOVERING','PROTECTED')" in src
    assert "planned_quantity - coalesce(actual_quantity, 0)" in src


def test_entry_lock_waits_instead_of_dropping_the_signal():
    from app import orb_entry

    src = inspect.getsource(orb_entry.process_breakout_signal)
    assert "pg_try_advisory_xact_lock" not in src
    assert "pg_advisory_xact_lock" in src and "lock_timeout" in src


# ── Opening range: REST bars are authoritative over a partial stream ─────────────


async def test_partial_stream_does_not_override_rest_opening_range():
    from app import orb_or_collection
    from app.brokers.orb_stream import ORBStream

    sess = _sess()
    sess.or_data["NVDA"] = {"or_open": Decimal("100"), "or_high": Decimal("103"),
                            "or_low": Decimal("98"), "or_close": Decimal("102"),
                            "or_volume": 50_000, "is_bullish": True}
    stream = ORBStream.__new__(ORBStream)
    stream._accum = {"NVDA": {"or_open": Decimal("101"), "or_high": Decimal("101.5"),
                              "or_low": Decimal("100.8"), "or_close": Decimal("101.2"),
                              "or_volume": 900, "trade_count": 12, "first_ts": None}}
    stream._finalized, stream._armed, stream._prev_price = {}, {}, {}
    await orb_or_collection._finalize_or_from_stream(
        stream, ["NVDA"], date(2026, 12, 16), session=sess)
    assert sess.or_data["NVDA"]["or_high"] == Decimal("103")
    assert sess.or_data["NVDA"]["or_low"] == Decimal("98")


# ── TTL cancel robustness ────────────────────────────────────────────────────────


async def test_cancel_order_retries_rate_limit_then_succeeds(monkeypatch):
    from app.execution import alpaca

    codes = iter([429, 503, 204])
    transport = httpx.MockTransport(lambda req: httpx.Response(next(codes)))
    ex = alpaca.AlpacaExecutor.__new__(alpaca.AlpacaExecutor)
    ex._client = httpx.AsyncClient(transport=transport)
    ex._base = "https://paper-api.alpaca.markets"
    monkeypatch.setattr(alpaca.asyncio, "sleep", AsyncMock())
    assert await ex.cancel_order("abc") is True


async def test_cancel_order_not_cancelable_returns_false_without_retry(monkeypatch):
    from app.execution import alpaca

    seen = []
    transport = httpx.MockTransport(lambda req: seen.append(1) or httpx.Response(422))
    ex = alpaca.AlpacaExecutor.__new__(alpaca.AlpacaExecutor)
    ex._client = httpx.AsyncClient(transport=transport)
    ex._base = "https://paper-api.alpaca.markets"
    assert await ex.cancel_order("abc") is False and len(seen) == 1


async def test_stale_working_entry_is_cancelled_by_the_sweep():
    from app import orb_entry

    sess = _sess(_pos())
    factory, _ = _db_factory(rows=[{"id": "p1", "symbol": "NVDA", "broker_order_id": "e1"}])
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.return_value = SimpleNamespace(
        status="new", filled_qty=0)
    poll = AsyncMock()
    with patch.object(orb_entry, "_sessions", factory), \
         patch.object(orb_entry, "_poll_cancel_until_terminal", poll):
        await orb_entry.cancel_stale_entries(executor, session=sess)
    executor.cancel_order.assert_awaited_once_with("e1")
    poll.assert_awaited_once()


async def test_stale_sweep_leaves_entries_with_shares_to_reconcile():
    from app import orb_entry

    sess = _sess(_pos())
    factory, _ = _db_factory(rows=[{"id": "p1", "symbol": "NVDA", "broker_order_id": "e1"}])
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.return_value = SimpleNamespace(
        status="partially_filled", filled_qty=10)
    with patch.object(orb_entry, "_sessions", factory):
        await orb_entry.cancel_stale_entries(executor, session=sess)
    executor.cancel_order.assert_not_awaited()


async def test_zero_fill_cancel_closes_oto_rows_marked_protected():
    from app import orb_entry

    pos = _pos(state=ORBPositionState.SUBMITTED)
    sess = _sess(pos)
    factory, db = _db_factory()
    executor = AsyncMock()
    executor.get_order_state_by_broker_id.return_value = SimpleNamespace(
        status="canceled", filled_qty=0, avg_price=None)
    with patch.object(orb_entry, "_sessions", factory), \
         patch.object(orb_entry.asyncio, "sleep", AsyncMock()):
        await orb_entry._poll_cancel_until_terminal("p1", "e1", "NVDA", executor, sess)
    upd = [q for q in _sql(db) if "SET state='CANCELED'" in q]
    assert upd and "state IN ('SUBMITTED','PROTECTED')" in upd[0]
    assert pos.state == ORBPositionState.CANCELED


async def test_ttl_cancel_failure_still_confirms_terminal_state():
    from app import orb_entry

    pos = _pos(state=ORBPositionState.SUBMITTED)
    sess = _sess(pos)
    executor = AsyncMock()
    executor.cancel_order.side_effect = httpx.ConnectError("down")
    poll = AsyncMock()
    with patch.object(orb_entry, "_poll_cancel_until_terminal", poll), \
         patch.object(orb_entry.asyncio, "sleep", AsyncMock()):
        await orb_entry._cancel_if_unfilled("p1", "e1", "NVDA", executor, ttl=0, session=sess)
    poll.assert_awaited_once()


# ── Restart: never a second entry while the first may be live ────────────────────


async def test_reserved_lookup_failure_blocks_the_symbol():
    sess = _sess(_pos(state=ORBPositionState.RESERVED))
    executor = AsyncMock()
    executor.get_order_state.side_effect = RuntimeError("timeout")
    created = []
    with patch.object(orb_restore.asyncio, "create_task",
                      lambda coro, name=None: created.append(coro.close()) or MagicMock()):
        await orb_restore._resolve_reserved_after_restart("p1", "NVDA", executor, sess)
    assert "NVDA" in sess.session_entries               # a new breakout is refused
    assert len(created) == 1                            # retried in the background


async def test_reserved_never_submitted_releases_only_its_own_block():
    sess = _sess(_pos(state=ORBPositionState.RESERVED))
    sess.session_entries.add("NVDA")                    # blocked by an earlier closed trade
    factory, _ = _db_factory()
    executor = AsyncMock()
    executor.get_order_state.return_value = None
    with patch.object(orb_restore, "_sessions", factory):
        await orb_restore._resolve_reserved_after_restart("p1", "NVDA", executor, sess)
    assert "NVDA" in sess.session_entries


async def test_eod_adopts_a_reserved_row_that_is_live_at_the_broker():
    sess = _sess(_pos(state=ORBPositionState.RESERVED))
    rows = [{"id": "p1", "symbol": "NVDA", "state": "RESERVED", "actual_quantity": 0,
             "broker_order_id": None, "stop_order_id": None}]
    factory, db = _db_factory(rows=rows)
    executor = AsyncMock()
    executor.get_order_state.return_value = SimpleNamespace(
        status="new", filled_qty=0, broker_order_id="live-1")
    cancel = AsyncMock()
    with patch.object(orb_eod, "_sessions", factory), \
         patch.object(orb_eod, "_eod_cancel_entry_order", cancel), \
         patch("app.orb_monitor.reconcile_position", AsyncMock()):
        await orb_eod.eod_liquidation("sid-1", executor, session=sess)
    cancel.assert_awaited_once_with("NVDA", "live-1", executor)
    sql = _sql(db)
    assert any("SET state='RECOVERING'" in q for q in sql)
    assert not any("SET state='CANCELED' WHERE id=:pid AND state='RESERVED'" in q for q in sql)


async def test_recovering_row_with_no_broker_order_is_released():
    pos = _pos(state=ORBPositionState.RECOVERING)
    sess = _sess(pos)
    factory, db = _db_factory()
    executor = AsyncMock()
    executor.get_order_state.return_value = None
    with patch.object(orb_monitor, "_sessions", factory):
        await orb_monitor._release_recovering_without_order("p1", pos, executor, sess)
    assert pos.state == ORBPositionState.CANCELED
    assert any("RELEASED" in q for q in _sql(db))


async def test_recovering_row_with_broker_order_is_kept():
    pos = _pos(state=ORBPositionState.RECOVERING)
    executor = AsyncMock()
    executor.get_order_state.return_value = SimpleNamespace(status="new", filled_qty=0)
    await orb_monitor._release_recovering_without_order("p1", pos, executor, _sess(pos))
    assert pos.state == ORBPositionState.RECOVERING


def test_stale_sweep_runs_as_its_own_task_not_inside_reconcile():
    src = inspect.getsource(orb_monitor._periodic_reconciliation)
    assert "await cancel_stale_entries" not in src
    assert "asyncio.create_task(" in src and "_guarded_stale_sweep" in src
    assert "_sweep_task is None or _sweep_task.done()" in src


async def test_flatten_alert_does_not_delay_liquidation():
    import asyncio

    sess = _sess(_pos())
    order = []

    async def _slow_notify(*_a, **_k):
        await asyncio.sleep(0.05)
        order.append("alert")

    async def _liq(*_a, **_k):
        order.append("liquidate")

    with patch("app.alerting.notify", _slow_notify), \
         patch.object(orb_eod, "eod_liquidation", _liq), \
         patch.object(orb_risk, "_flatten_until_flat", AsyncMock()):
        await orb_risk.flatten_session(AsyncMock(), sess, "TEST")
        await asyncio.sleep(0.1)
    assert order == ["liquidate", "alert"]


# ── Prior-session cleanup: rows flat by their own fills are closed, not leaked ──────


async def test_prior_session_row_flat_by_fills_is_closed_and_released():
    """A RESERVED/zero-fill row from a crashed session whose symbol is still held (by
    another position) was skipped forever — open row, held reservation."""
    from app import orb_cleanup

    factory, db = _db_factory()
    executor = AsyncMock()
    executor.get_symbol_holding.return_value = 50      # shares held for another reason
    row = {"symbol": "NVDA", "id": "p-old", "session": date(2026, 12, 15),
           "actual_quantity": None, "planned_quantity": 20, "stop_order_id": None}
    with patch.object(orb_cleanup, "_sessions", factory), \
         patch.object(orb_cleanup, "_cancel_residual_stop_and_target", AsyncMock()), \
         patch("app.orb_monitor.strategy_remaining_shares", AsyncMock(return_value=0)), \
         patch.object(orb_cleanup, "_submit_residual_exit", AsyncMock()) as exit_:
        await orb_cleanup._close_one_residual_position(row, executor)
    exit_.assert_not_awaited()                           # never sells the other shares
    sql = _sql(db)
    assert any("THEN 'CANCELED' ELSE 'CLOSED'" in q for q in sql)
    assert any("orb_reservations" in q and "RELEASED" in q for q in sql)


# ── Strategy rules: live follows RULE_MANIFEST (same source as the backtest) ─────────


async def test_breakeven_disabled_by_manifest_never_touches_the_stop(monkeypatch):
    from app import orb_stops
    from app.research import alt_orb

    monkeypatch.setitem(alt_orb.RULE_MANIFEST, "breakeven_at_r",
                        (None,) + alt_orb.RULE_MANIFEST["breakeven_at_r"][1:])
    executor = AsyncMock()
    factory, db = _db_factory()
    with patch.object(orb_stops, "_sessions", factory):
        await orb_stops._check_and_move_breakeven("p1", executor, session=_sess(_pos()))
    db.execute.assert_not_awaited()
    executor.replace_stop.assert_not_awaited()


def test_breakeven_threshold_scales_with_configured_r():
    from app.orb_stops import _should_move_to_breakeven

    move, risk, target = _should_move_to_breakeven(
        Decimal("100"), Decimal("98"), Decimal("103"), Decimal("1.5"))
    assert (move, risk, target) == (True, Decimal("2"), Decimal("103.0"))


def test_eod_times_come_from_the_manifest():
    from app.research import alt_orb

    src = inspect.getsource(orb_eod)
    assert "timedelta(minutes=30)" not in src and "timedelta(minutes=15)" not in src
    assert alt_orb._ENTRY_CUTOFF_DELTA == timedelta(
        minutes=alt_orb.RULE_MANIFEST["entry_cutoff_min_before_close"][0])
