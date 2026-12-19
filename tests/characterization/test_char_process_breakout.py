"""Characterization tests for app.orb_entry.process_breakout_signal.

Pins TODAY's observable behaviour of every branch so the function can be decomposed
without changing it: the rejection reason persisted (and the exact call shape), the SQL
issued (order and params), the broker calls, the session-state mutations and the return
value. Tests only: production code is not modified.

Real collaborators run wherever they are pure or DB/broker-backed (check_entry_allowed,
_check_entry_preconditions, _check_symbol_exclusion, _fetch_and_classify_quote,
_compute_entry_allocation + orb_portfolio.allocate, compute_entry_size,
_insert_entry_to_db, _record_bracket_submission, _abort_entry_before_submit,
_entry_definitively_rejected) against FakeDB / a mocked executor. Patched: the kill
switch reads, the macro calendar, the worker fence, the entry-cutoff clock check, the
rejection/attribution writers (asserted as calls) and the fire-and-forget tasks
(_cancel_if_unfilled, reconcile_position).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import httpx
import pytest

from app import orb_entry, orb_risk
from app.config import TradingMode, settings
from app.execution.intents import (
    AccountState,
    BuyIntent,
    ORBPosition,
    ORBPositionState,
    ORBSessionState,
    OrderState,
)
from app.orb_entry import compute_entry_size, process_breakout_signal
from app.orb_risk import KillSwitch
from app.orb_utilities import _position_id
from app.research import alt_orb
from tests.characterization._fakes import FakeDB, FakeSessions, heads, patch_sessions

SID = "char-sess-2030-01-02"
SDATE = date(2030, 1, 2)
TRIG_TIME = datetime(2030, 1, 2, 15, 0, tzinfo=UTC)  # 10:00 ET
OBSERVED = datetime(2030, 1, 2, 15, 0, 30, tzinfo=UTC)
FINALIZED = datetime(2030, 1, 2, 14, 36, tzinfo=UTC)
CLOSE = datetime(2030, 1, 2, 21, 0, tzinfo=UTC)
TRIGGER = Decimal("20.05")
ACCOUNT = AccountState(
    id="acct-char", account_number="PA-CHAR", equity=Decimal("100000"),
    cash=Decimal("100000"), buying_power=Decimal("400000"),
)
PID0 = _position_id(SID, "AAAA", 0)
ENTRY_TTL = int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
RETEST_TTL = int(alt_orb.RULE_MANIFEST["entry_retest_ttl_seconds"][0])

# Statements of the trading transaction up to (and including) the allocation queries.
LOCKED_PREFIX = [
    "SET LOCAL lock_timeout",
    "SELECT pg_advisory_xact_lock(hashtext(:key))",
    "SELECT state FROM",
    "SELECT symbol, planned_entry_price,",
    "SELECT planned_entry_price, GREATEST(planned_quantity",
    "SELECT count(*) FROM",
]
INSERTS = [
    "INSERT INTO orb_signals",
    "INSERT INTO orb_positions",
    "INSERT INTO orb_reservations",
    "INSERT INTO orb_commands",
]


def _cand(**over: Any) -> dict[str, Any]:
    c: dict[str, Any] = {
        "symbol": "AAAA",
        "asset_id": "asset-aaaa",
        "is_bullish": True,
        "or_open": Decimal("19.40"),
        "or_high": Decimal("20.00"),
        "or_low": Decimal("19.00"),
        "or_close": Decimal("19.90"),
        "entry_limit": Decimal("20.10"),
        "stop_reference": Decimal("19.00"),
        "or_volume": 1_000_000,
        "liquidity_volume": None,
        "is_etf_floor": False,
    }
    c.update(over)
    return c


def _sess(**over: Any) -> ORBSessionState:
    # parametrize values are built at collection time: copy containers so runs never share
    # them, and stamp suspected halts at run time (they expire after SUSPECTED_HALT_TTL)
    over = {k: (v.copy() if isinstance(v, (dict, set)) else v) for k, v in over.items()}
    if "suspected_halts" in over:
        over["suspected_halts"] = {s: datetime.now(UTC) for s in over["suspected_halts"]}
    return ORBSessionState(session_id=SID, session_date=SDATE, **over)


def _trade(price: str | int) -> dict[str, Any]:
    return {"p": price, "t": datetime.now(UTC).isoformat()}


def _executor(last: str | int = "20.05", holding: int | None = None) -> AsyncMock:
    ex = AsyncMock()
    ex.get_symbol_holding = AsyncMock(return_value=holding)
    ex.get_latest_trade = AsyncMock(side_effect=lambda *_a, **_k: _trade(last))
    ex.submit_entry = AsyncMock(
        return_value=SimpleNamespace(broker_order_id="brk-entry-aaaa", stop_broker_id="brk-stop-aaaa")
    )
    ex.get_order_state = AsyncMock(return_value=None)
    ex.get_order_state_by_broker_id = AsyncMock(return_value=None)
    return ex


def _db(open_count: int = 0, existing: str | None = None, reserved: list[Any] | None = None,
        **extra: Any) -> FakeDB:
    return FakeDB(
        rows=[
            ("GREATEST(planned_quantity", reserved or []),
            *extra.get("rows", []),
        ],
        scalars=[
            ("SELECT state FROM orb_positions WHERE id=:pid", existing),
            ("AND symbol=:sym", extra.get("orb_owns", 0)),
            ("SELECT count(*) FROM orb_positions", open_count),
        ],
    )


@dataclass
class Outcome:
    db: FakeDB
    ex: AsyncMock
    sess: ORBSessionState
    rej: AsyncMock
    attr: AsyncMock
    cancel: AsyncMock
    recon: AsyncMock
    ks_gate: AsyncMock
    ks_late: AsyncMock
    cutoff: MagicMock
    result: Any = None
    extra: dict[str, Any] = field(default_factory=dict)


@contextlib.contextmanager
def _settings(**over: Any) -> Iterator[None]:
    vals: dict[str, Any] = {
        "ALTOGUARDA_ORB_MAX_OPEN_POSITIONS": 20,
        "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD": "1000",
        "ALTOGUARDA_PDT_MIN_EQUITY_USD": "25000",
        "ALTOGUARDA_PAPER_ACCOUNT_ID": "acct-settings",
        "ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD": "ACCOUNT_EQUITY",
        "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS": True,
        "TRADING_MODE": TradingMode.PAPER,
    }
    vals.update(over)
    with contextlib.ExitStack() as st:
        for k, v in vals.items():
            st.enter_context(patch.object(settings, k, v))
        yield


async def _run(
    sess: ORBSessionState | None = None,
    cand: dict[str, Any] | None = None,
    *,
    db: FakeDB | None = None,
    ex: AsyncMock | None = None,
    account: AccountState = ACCOUNT,
    trigger: Decimal = TRIGGER,
    observed: datetime = OBSERVED,
    ks_gate: KillSwitch | None = None,
    ks_late: KillSwitch | None = None,
    fenced: bool = False,
    cutoff: bool = False,
    macro: str | None = None,
    settings_over: dict[str, Any] | None = None,
    extra_patches: list[Any] | None = None,
) -> Outcome:
    sess = sess or _sess()
    cand = cand or _cand()
    db = db or _db()
    ex = ex or _executor()
    out = Outcome(
        db=db, ex=ex, sess=sess, rej=AsyncMock(), attr=AsyncMock(), cancel=AsyncMock(),
        recon=AsyncMock(), ks_gate=AsyncMock(return_value=ks_gate or KillSwitch()),
        ks_late=AsyncMock(return_value=ks_late or KillSwitch()),
        cutoff=MagicMock(return_value=cutoff),
    )
    with contextlib.ExitStack() as st:
        st.enter_context(_settings(**(settings_over or {})))
        st.enter_context(patch_sessions(FakeSessions(db)))
        st.enter_context(patch("app.orb_worker._session", sess))
        st.enter_context(patch.object(orb_risk, "read_kill_switch", out.ks_gate))
        st.enter_context(patch.object(orb_risk, "is_macro_blackout_day", return_value=macro))
        st.enter_context(patch.object(orb_entry, "read_kill_switch", out.ks_late))
        st.enter_context(patch.object(orb_entry, "trading_fenced", return_value=fenced))
        st.enter_context(patch.object(orb_entry, "entry_cutoff_too_close", out.cutoff))
        st.enter_context(patch.object(orb_entry, "_persist_signal_rejection", out.rej))
        st.enter_context(patch.object(orb_entry, "_persist_attribution_safe", out.attr))
        st.enter_context(patch.object(orb_entry, "_cancel_if_unfilled", out.cancel))
        st.enter_context(patch.object(orb_entry, "reconcile_position", out.recon))
        for p in extra_patches or []:
            st.enter_context(p)
        out.result = await process_breakout_signal(  # type: ignore[func-returns-value]
            SID, cand, trigger, TRIG_TIME, observed, account, ex, CLOSE, FINALIZED,
            session=sess,
        )
        for t in list(sess.attribution_tasks):
            await t
        for _ in range(3):  # let fire-and-forget tasks (TTL cancel, reconcile) start
            await asyncio.sleep(0)
    return out


def _assert_rejected_early(out: Outcome, reason: str) -> None:
    """A refusal before the trading transaction: one rejection row, nothing else."""
    assert out.result is None
    out.rej.assert_awaited_once_with(SID, ANY, TRIGGER, TRIG_TIME, reason, session=out.sess)
    assert out.rej.await_args is not None and out.rej.await_args.kwargs == {"session": out.sess}
    assert not out.db.find("pg_advisory_xact_lock")
    assert not out.db.find("INSERT")
    out.ex.submit_entry.assert_not_awaited()
    out.attr.assert_not_called()
    out.cancel.assert_not_called()
    out.recon.assert_not_called()
    assert out.sess.session_entries == set()
    assert out.sess.session_stats == {}


# ── 1. Refusals before the trading transaction ────────────────────────────────


async def test_symbol_already_entered_returns_silently() -> None:
    sess = _sess()
    sess.session_entries.add("AAAA")
    out = await _run(sess)
    assert out.result is None
    out.rej.assert_not_called()
    assert out.db.calls == []
    out.ex.get_symbol_holding.assert_not_awaited()
    out.ex.get_latest_trade.assert_not_awaited()
    out.ex.submit_entry.assert_not_awaited()
    assert sess.session_entries == {"AAAA"} and sess.session_stats == {}


async def test_unrelated_holding_rejected() -> None:
    out = await _run(ex=_executor(holding=50), db=_db(orb_owns=0))
    _assert_rejected_early(out, "UNRELATED_HOLDING_EXISTS")
    call = out.db.one("AND symbol=:sym")
    assert call.kind == "scalar" and call.params == {"sid": SID, "sym": "AAAA"}
    out.ex.get_symbol_holding.assert_awaited_once_with("AAAA")
    out.ex.get_latest_trade.assert_not_awaited()


async def test_holding_owned_by_this_session_passes_the_exclusion() -> None:
    out = await _run(ex=_executor(holding=50), db=_db(orb_owns=1))
    out.rej.assert_not_called()
    out.ex.submit_entry.assert_awaited_once()


@pytest.mark.parametrize(
    ("cand_over", "trigger", "observed", "reason"),
    [
        ({"is_bullish": False}, TRIGGER, OBSERVED, "BEARISH_OR_DOJI"),
        ({}, TRIGGER, FINALIZED, "BEFORE_FINALIZATION"),
        ({}, TRIGGER, datetime(2030, 1, 2, 20, 50, tzinfo=UTC), "ENTRY_WINDOW_CLOSED"),
        ({"entry_limit": None}, TRIGGER, OBSERVED, "NO_ENTRY_LIMIT"),
        ({"stop_reference": None}, TRIGGER, OBSERVED, "NO_STOP_REFERENCE"),
        ({}, Decimal("20.11"), OBSERVED, "PRICE_EXCEEDS_LIMIT"),
    ],
)
async def test_precondition_refusals(
    cand_over: dict[str, Any], trigger: Decimal, observed: datetime, reason: str
) -> None:
    out = await _run(cand=_cand(**cand_over), trigger=trigger, observed=observed)
    assert out.result is None
    out.rej.assert_awaited_once_with(SID, ANY, trigger, TRIG_TIME, reason, session=out.sess)
    assert out.rej.await_args is not None and out.rej.await_args.kwargs == {"session": out.sess}
    assert out.db.calls == []
    out.ks_gate.assert_not_awaited()
    out.ex.get_latest_trade.assert_not_awaited()
    out.ex.submit_entry.assert_not_awaited()
    assert out.sess.session_entries == set() and out.sess.session_stats == {}


async def test_daily_loss_limit_counts_realized_plus_unrealized() -> None:
    # -600 realized + -400 unrealized hits the 1000 limit exactly (<= is a breach)
    out = await _run(_sess(realized_pnl=Decimal("-600"), unrealized_pnl=Decimal("-400")))
    _assert_rejected_early(out, "DAILY_LOSS_LIMIT_REACHED")
    out.ks_gate.assert_not_awaited()


async def test_daily_loss_just_inside_limit_proceeds() -> None:
    out = await _run(_sess(realized_pnl=Decimal("-600"), unrealized_pnl=Decimal("-399.99")))
    out.rej.assert_not_called()
    out.ex.submit_entry.assert_awaited_once()


async def test_daily_loss_limit_misconfigured_fails_closed() -> None:
    out = await _run(settings_over={"ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD": "not-a-number"})
    _assert_rejected_early(out, "DAILY_LOSS_LIMIT_MISCONFIGURED")


def _blocked_account(**kw: Any) -> AccountState:
    base: dict[str, Any] = dict(
        id="acct-char", account_number="PA-CHAR", equity=Decimal("100000"),
        cash=Decimal("100000"), buying_power=Decimal("400000"),
    )
    base.update(kw)
    return AccountState(**base)


def _open_positions(n: int, state: ORBPositionState = ORBPositionState.PROTECTED) -> dict[str, ORBPosition]:
    return {
        f"open-{i}": ORBPosition(position_id=f"open-{i}", symbol=f"Z{i:03d}", state=state)
        for i in range(n)
    }


@pytest.mark.parametrize(
    ("label", "sess_over", "account", "kw", "reason", "kill_switch_read"),
    [
        ("macro", {}, ACCOUNT, {"macro": "FOMC_DAY"}, "FOMC_DAY", False),
        ("halt_reason", {"entries_halt_reason": "DAILY_LOSS_FLATTEN"}, ACCOUNT, {},
         "DAILY_LOSS_FLATTEN", False),
        ("degraded", {"risk_degraded": {"RISK_MONITOR_FAILING"}}, ACCOUNT, {},
         "RISK_MONITOR_FAILING", False),
        ("kill_entries", {}, ACCOUNT, {"ks_gate": KillSwitch(entries_halted=True)},
         "KILL_SWITCH", True),
        ("kill_flatten", {}, ACCOUNT, {"ks_gate": KillSwitch(flatten_requested=True)},
         "KILL_SWITCH", True),
        ("halted", {"halted_symbols": {"AAAA"}}, ACCOUNT, {}, "SYMBOL_HALTED", True),
        ("suspected_halt", {"suspected_halts": {"AAAA": datetime.now(UTC)}}, ACCOUNT, {},
         "SYMBOL_HALTED", True),
        ("eligibility", {"eligibility_excluded": {"AAAA": ["SPLIT", "EX_DIV"]}}, ACCOUNT, {},
         "ELIGIBILITY_EXCLUDED:EX_DIV,SPLIT", True),
        ("catalyst", {"catalyst_vetoed": {"AAAA": ["OFFERING_PRICED"]}}, ACCOUNT, {},
         "CATALYST_VETO:OFFERING_PRICED", True),
        ("trading_blocked", {}, _blocked_account(trading_blocked=True), {},
         "ACCOUNT_BLOCKED", True),
        ("account_blocked", {}, _blocked_account(account_blocked=True), {},
         "ACCOUNT_BLOCKED", True),
        ("pdt_flag", {}, _blocked_account(equity=Decimal("20000"), pattern_day_trader=True), {},
         "PDT_PROTECTION", True),
        ("pdt_count", {}, _blocked_account(equity=Decimal("20000"), daytrade_count=3), {},
         "PDT_PROTECTION", True),
        ("max_positions", {"active_positions": _open_positions(20)}, ACCOUNT, {},
         "MAX_OPEN_POSITIONS", True),
    ],
)
async def test_entry_gate_refusals(
    label: str, sess_over: dict[str, Any], account: AccountState, kw: dict[str, Any],
    reason: str, kill_switch_read: bool,
) -> None:
    sess = _sess(**sess_over)
    positions_before = dict(sess.active_positions)
    out = await _run(sess, account=account, **kw)
    _assert_rejected_early(out, reason)
    assert out.ks_gate.await_count == (1 if kill_switch_read else 0)
    if kill_switch_read:
        assert out.ks_gate.await_args is not None and out.ks_gate.await_args.args == ()
    out.ex.get_latest_trade.assert_not_awaited()
    assert sess.active_positions == positions_before


async def test_stale_risk_data_does_not_block_a_flat_session() -> None:
    out = await _run(_sess(risk_degraded={"RISK_DATA_STALE"}))
    out.rej.assert_not_called()
    out.ex.submit_entry.assert_awaited_once()


async def test_stale_risk_data_blocks_when_a_position_is_open() -> None:
    sess = _sess(risk_degraded={"RISK_DATA_STALE"}, active_positions=_open_positions(1))
    out = await _run(sess)
    _assert_rejected_early(out, "RISK_DATA_STALE")


async def test_terminal_positions_do_not_count_toward_the_gate_cap() -> None:
    sess = _sess(active_positions=_open_positions(20, ORBPositionState.CLOSED))
    out = await _run(sess)
    out.rej.assert_not_called()
    out.ex.submit_entry.assert_awaited_once()


@pytest.mark.parametrize("trade", [{"p": 0, "t": "x"}, {"p": "20.05"}, {"p": "20.05", "t": "2000-01-01T00:00:00Z"}])
async def test_invalid_quote_rejected(trade: dict[str, Any]) -> None:
    ex = _executor()
    ex.get_latest_trade = AsyncMock(return_value=trade)
    out = await _run(ex=ex)
    _assert_rejected_early(out, "INVALID_QUOTE")
    ex.get_latest_trade.assert_awaited_once_with("AAAA", "iex")


async def test_quote_fetch_exception_rejected_as_invalid_quote() -> None:
    ex = _executor()
    ex.get_latest_trade = AsyncMock(side_effect=RuntimeError("boom"))
    out = await _run(ex=ex)
    _assert_rejected_early(out, "INVALID_QUOTE")


# ── 2. Refusals inside the advisory lock ──────────────────────────────────────


async def test_advisory_lock_acquired_with_session_key_before_anything_else() -> None:
    out = await _run()
    first = out.db.calls[:2]
    assert first[0].sql == "SET LOCAL lock_timeout = '10s'" and first[0].params is None
    assert first[1].sql == "SELECT pg_advisory_xact_lock(hashtext(:key))"
    assert first[1].params == {"key": f"orb-entry:{SID}"}
    assert first[0].begin and first[0].txn == first[1].txn


async def test_lock_timeout_propagates_and_drops_the_signal() -> None:
    db = _db()
    db.row_rules.insert(0, ("pg_advisory_xact_lock", TimeoutError("lock timeout")))
    with pytest.raises(TimeoutError):
        await _run(db=db)
    assert heads(db) == ["SET LOCAL lock_timeout", "SELECT pg_advisory_xact_lock(hashtext(:key))"]


async def test_lock_timeout_outcome_has_no_side_effects() -> None:
    db = _db()
    db.row_rules.insert(0, ("pg_advisory_xact_lock", TimeoutError("lock timeout")))
    sess = _sess()
    ex = _executor()
    with pytest.raises(TimeoutError):
        await _run(sess, db=db, ex=ex)
    ex.submit_entry.assert_not_awaited()
    assert not db.find("INSERT")
    assert sess.session_entries == set() and sess.session_stats == {}


async def test_duplicate_position_row_returns_without_rejection() -> None:
    out = await _run(db=_db(existing="SUBMITTED"))
    assert out.result is None
    assert heads(out.db) == LOCKED_PREFIX[:3]
    assert out.db.calls[2].kind == "scalar" and out.db.calls[2].params == {"pid": PID0}
    out.rej.assert_not_called()
    out.cutoff.assert_not_called()
    out.ex.submit_entry.assert_not_awaited()
    out.attr.assert_not_called()
    assert out.sess.session_entries == set() and out.sess.session_stats == {}


async def test_entry_cutoff_too_close_rejected_with_session() -> None:
    out = await _run(cutoff=True)
    out.rej.assert_awaited_once_with(
        SID, ANY, TRIGGER, TRIG_TIME, "ENTRY_CUTOFF_TOO_CLOSE", session=out.sess
    )
    assert heads(out.db) == LOCKED_PREFIX[:3]
    (now_arg, close_arg, rules_arg), _ = out.cutoff.call_args
    assert close_arg == CLOSE and now_arg.tzinfo is not None
    assert rules_arg is out.sess.rules  # the session's own rules (playbook-aware)
    out.ex.submit_entry.assert_not_awaited()
    assert out.sess.session_entries == set() and out.sess.session_stats == {}


@pytest.mark.parametrize(
    ("cand_over", "reason", "stmts"),
    [
        ({"or_volume": 0}, "ZERO_QUANTITY:q_liquidity", 5),
        ({"or_volume": 400}, "BELOW_MIN_QUANTITY:4:q_liquidity", 5),
        # liquidity_volume, when set, overrides or_volume for the liquidity cap
        ({"or_volume": 1_000_000, "liquidity_volume": 300}, "BELOW_MIN_QUANTITY:3:q_liquidity", 5),
    ],
)
async def test_allocation_quantity_refusals(cand_over: dict[str, Any], reason: str, stmts: int) -> None:
    out = await _run(cand=_cand(**cand_over))
    out.rej.assert_awaited_once_with(SID, ANY, TRIGGER, TRIG_TIME, reason, session=out.sess)
    assert out.rej.await_args is not None and out.rej.await_args.kwargs == {"session": out.sess}
    assert heads(out.db) == LOCKED_PREFIX[:stmts]
    out.ex.submit_entry.assert_not_awaited()
    assert out.sess.session_entries == set() and out.sess.session_stats == {}


async def test_db_open_position_cap_refusal() -> None:
    out = await _run(db=_db(open_count=20))
    out.rej.assert_awaited_once_with(SID, ANY, TRIGGER, TRIG_TIME, "MAX_OPEN_POSITIONS", session=out.sess)
    assert heads(out.db) == LOCKED_PREFIX
    cnt = out.db.calls[5]
    assert cnt.kind == "scalar" and cnt.params == {"sid": SID}
    assert "state NOT IN ('CLOSED','CANCELED','REJECTED')" in cnt.sql
    out.ex.submit_entry.assert_not_awaited()


async def test_buying_power_net_of_reserved_notional_refusal() -> None:
    # 225 sh x 20.10 = 4522.50 fits 5000 bp, but 1000 of it is reserved by working entries
    reserved = [{"planned_entry_price": Decimal("10"), "planned_quantity": 100}]
    acct = _blocked_account(buying_power=Decimal("5000"))
    out = await _run(db=_db(reserved=reserved), account=acct)
    out.rej.assert_awaited_once_with(SID, ANY, TRIGGER, TRIG_TIME, "INSUFFICIENT_BUYING_POWER", session=out.sess)
    assert heads(out.db) == LOCKED_PREFIX
    out.ex.submit_entry.assert_not_awaited()


async def test_buying_power_without_reservations_accepts() -> None:
    acct = _blocked_account(buying_power=Decimal("5000"))
    out = await _run(account=acct)
    out.rej.assert_not_called()
    assert out.ex.submit_entry.await_args is not None
    assert out.ex.submit_entry.await_args.args[0].quantity == 225


async def test_zero_buying_power_skips_the_buying_power_check() -> None:
    out = await _run(account=_blocked_account(buying_power=Decimal("0")))
    out.rej.assert_not_called()
    out.ex.submit_entry.assert_awaited_once()


async def test_reserved_notional_reduces_cash_for_sizing() -> None:
    # cash 5000 - reserved 2000 -> q_cash = floor(3000 / 20.10) = 149
    reserved = [{"planned_entry_price": Decimal("20"), "planned_quantity": 100}]
    acct = _blocked_account(cash=Decimal("5000"), buying_power=Decimal("0"))
    out = await _run(db=_db(reserved=reserved), account=acct)
    assert out.ex.submit_entry.await_args is not None
    assert out.ex.submit_entry.await_args.args[0].quantity == 149
    res = out.db.one("GREATEST(planned_quantity")
    assert res.params == {"sid": SID}
    assert "state IN ('RESERVED','SUBMITTED','RECOVERING','PROTECTED')" in res.sql


async def test_live_mode_guard_rejection_is_truncated_to_50_chars() -> None:
    long_reason = "LIVE_GUARD_REASON_" + "X" * 80
    guard = MagicMock(return_value=long_reason)
    out = await _run(
        settings_over={"TRADING_MODE": TradingMode.LIVE},
        extra_patches=[patch("app.services.live_trading_guards.run_all_live_guards", guard)],
    )
    out.rej.assert_awaited_once_with(
        SID, ANY, TRIGGER, TRIG_TIME, f"LIVE_GUARD:{long_reason[:50]}", session=out.sess
    )
    kw = guard.call_args.kwargs
    assert kw["equity"] == Decimal("100000")
    assert kw["planned_notional"] == Decimal("20.10") * 225
    assert kw["planned_risk"] == Decimal("1.10") * 225
    assert kw["daytrades_last_5_days"] == 0 and kw["consecutive_losses"] == 0
    assert kw["session_realized_pnl"] == Decimal("0")
    out.ex.submit_entry.assert_not_awaited()


# ── 3. Sizing (compute_entry_size) refusals ───────────────────────────────────


def _gate(enabled: bool = True, gate_active: bool = True) -> Any:
    return MagicMock(enabled=enabled, gate_active=gate_active)


@pytest.mark.parametrize(
    ("label", "sess_over", "or_volume", "reason", "last_lever"),
    [
        # only the strategy's own rules reject below the minimum (AI cuts are floored)
        ("bear", {"spy_below_sma200": True}, 900, "BELOW_MIN_QUANTITY_BEAR_REGIME:4",
         "regime_sizing"),
        ("vix", {"vix_stress": True}, 900, "BELOW_MIN_QUANTITY_VIX_STRESS:4", "regime_sizing"),
    ],
)
async def test_sizing_refusals_persist_lever_effects(
    label: str, sess_over: dict[str, Any], or_volume: int, reason: str, last_lever: str
) -> None:
    sess = _sess(**sess_over)
    out = await _run(sess, cand=_cand(or_volume=or_volume))
    assert out.rej.await_count == 1 and out.rej.await_args is not None
    args, kwargs = out.rej.await_args.args, out.rej.await_args.kwargs
    assert args == (SID, ANY, TRIGGER, TRIG_TIME, reason)
    assert set(kwargs) == {"session", "lever_effects"} and kwargs["session"] is sess
    effects = kwargs["lever_effects"]
    assert effects[-1]["lever_id"] == last_lever
    base_qty = or_volume // 100
    expected = compute_entry_size(
        base_qty=base_qty,
        base_planned_risk=Decimal("1.10") * base_qty,
        risk_budget=Decimal("0.0025") * Decimal("100000"),
        gate_active=bool(sess.intel_consumer),
        intel_tier=sess.intel_tier.get("AAAA", "unranked"),
        spy_below_sma200=sess.spy_below_sma200,
        vix_stress=sess.vix_stress,
        agi_direction_multiplier=sess.agi_direction_multiplier,
        agi_tail_multiplier=sess.agi_tail_multiplier,
        predicted_return_pct=sess.ranking_details.get("AAAA", {}).get("predicted_return_pct"),
        intel_model_tier=sess.intel_model_tier,
        open_positions=len(sess.active_positions),
        max_open_positions=20,
        disabled_levers=sess.agi_levers_disabled,
    )
    assert expected.rejection_reason == reason
    assert effects == [e.as_dict() for e in expected.lever_effects]
    assert heads(out.db) == LOCKED_PREFIX  # no INSERT
    out.attr.assert_not_called()
    out.ex.submit_entry.assert_not_awaited()
    assert sess.session_entries == set() and sess.session_stats == {}


@pytest.mark.parametrize(
    ("label", "sess_over", "or_volume", "floored_lever"),
    [
        ("doubtful", {"intel_consumer": _gate(), "intel_tier": {"AAAA": "doubtful"}}, 900,
         "doubtful_sizing"),
        ("agi_regime", {"intel_consumer": _gate(), "agi_direction_multiplier": 0.5}, 900,
         "regime_sizing"),
        ("model_haircut", {"intel_consumer": _gate(), "active_positions": _open_positions(12)},
         500, "model_haircut"),
        ("pred_return", {"intel_consumer": _gate(), "intel_tier": {"AAAA": "approved"},
                         "ranking_details": {"AAAA": {"predicted_return_pct": 0.3}}},
         600, "predicted_return_scaling"),
    ],
)
async def test_ai_cuts_below_min_are_floored_and_enter(
    label: str, sess_over: dict[str, Any], or_volume: int, floored_lever: str
) -> None:
    """2026-12-18 floor: these AI cuts used to reject (BELOW_MIN_QUANTITY_*:4); now the
    entry goes through at the minimum quantity (5) and the lever is marked floored."""
    sess = _sess(**sess_over)
    out = await _run(sess, cand=_cand(or_volume=or_volume))
    assert out.rej.await_count == 0
    out.ex.submit_entry.assert_awaited_once()
    intent = out.ex.submit_entry.await_args.args[0]
    assert intent.quantity == 5
    _, attr_kwargs = out.attr.call_args
    floored = [e for e in attr_kwargs["lever_effects"] if "floored_at_min=true" in (e.get("detail") or "")]
    assert [e["lever_id"] for e in floored] == [floored_lever]


# ── 4. Accepted path ──────────────────────────────────────────────────────────


async def test_accepted_oto_entry_full_outcome() -> None:
    sess = _sess()
    out = await _run(sess)
    db = out.db
    assert out.result is None
    out.rej.assert_not_called()

    # Trading transaction: lock -> idempotency -> allocation -> FK-ordered inserts (one txn)
    assert heads(db)[:10] == LOCKED_PREFIX + INSERTS
    trading_txn = {c.txn for c in db.calls[:10]}
    assert len(trading_txn) == 1 and all(c.begin for c in db.calls[:10])
    exposure = db.calls[3]
    assert exposure.params == {"sid": SID}

    sig_id = alt_orb.signal_id(SDATE, "AAAA", TRIG_TIME, Decimal("20.00"), "iex")
    sig, pos, res, cmd = (c.params for c in db.calls[6:10])
    assert sig is not None and pos is not None and res is not None and cmd is not None
    assert sig == {
        "id": sig_id, "sid": SID, "symbol": "AAAA", "or_high": "20.00", "trigger_price": "20.05",
        "trigger_time": TRIG_TIME, "qty": 225, "digest": alt_orb.config()["digest"],
    }
    assert pos == {
        "id": PID0, "sid": SID, "scope": settings.gate_scope, "acct": "acct-settings",
        "symbol": "AAAA", "asset_id": "asset-aaaa", "signal_id": sig_id, "qty": 225,
        "entry": "20.10", "stop": "19.00", "risk": "247.50",
        "version": f"{alt_orb.ID}.{alt_orb.VERSION}", "digest": alt_orb.config()["digest"],
    }
    assert res["pid"] == PID0 and res["cash"] == "4522.50" and res["notional"] == "4522.50"
    assert res["risk"] == "247.50"
    assert cmd["id"] == PID0 and cmd["pid"] == PID0
    assert json.loads(cmd["payload"]) == {
        "symbol": "AAAA", "qty": 225, "limit_price": "20.10", "side": "buy", "type": "limit",
        "time_in_force": "day", "client_order_id": PID0, "is_retest": False,
    }

    # Post-commit: late kill-switch read (uncached), broker POST, bracket bookkeeping
    out.ks_late.assert_awaited_once_with(max_age=0)
    out.ex.submit_entry.assert_awaited_once_with(
        BuyIntent(symbol="AAAA", quantity=225, limit_price=Decimal("20.10"),
                  client_order_id=PID0, order_type="limit", stop_price=Decimal("19.00"))
    )
    out.ex.get_order_state_by_broker_id.assert_not_awaited()
    assert heads(db)[10:] == [
        "UPDATE orb_positions SET",
        "INSERT INTO orb_commands",
        "UPDATE orb_positions SET",
    ]
    upd_sub, stop_cmd, upd_prot = db.calls[10:]
    assert upd_sub.txn == stop_cmd.txn == upd_prot.txn != db.calls[0].txn
    assert "state='SUBMITTED'" in upd_sub.sql
    assert upd_sub.params == {"oid": "brk-entry-aaaa", "pid": PID0}
    assert stop_cmd.params is not None and stop_cmd.params["ctype"] == "STOP"
    assert json.loads(stop_cmd.params["payload"]) == {
        "symbol": "AAAA", "qty": 225, "stop_price": "19.00", "broker_order_id": "brk-stop-aaaa",
    }
    assert "SET state='PROTECTED'" in upd_prot.sql
    assert upd_prot.params == {"soid": "brk-stop-aaaa", "stop": "19.00", "pid": PID0}

    # Attribution scheduled after the trading TX, with the sizing outcome
    out.attr.assert_called_once()
    assert out.attr.call_args is not None
    akw = dict(out.attr.call_args.kwargs)
    lever_ids = [e["lever_id"] for e in akw.pop("lever_effects")]
    assert akw == {
        "session_id": SID, "signal_id": sig_id, "account_id": "acct-char", "symbol": "AAAA",
        "intelligence_tier": "unranked", "consumption_result": "DISABLED",
        "baseline_quantity": 225, "actual_quantity": 225, "candidate_snapshot_id": None,
        "candidate_content_digest": None, "shadow_quantity": None, "session": sess,
    }
    assert lever_ids == [
        "doubtful_sizing", "market_regime_rule", "regime_sizing",
        "predicted_return_scaling", "model_haircut", "risk_budget_cap",
    ]
    assert sess.attribution_tasks == set()  # done-callback discarded it

    # Session state: OTO entries stay SUBMITTED in memory until reconcile sees the fill
    assert sess.session_entries == {"AAAA"}
    assert sess.session_stats == {"attempted": 1, "filled": 1}
    assert list(sess.active_positions) == [PID0]
    p = sess.active_positions[PID0]
    assert (p.symbol, p.state, p.session_id, p.is_etf_floor) == (
        "AAAA", ORBPositionState.SUBMITTED, SID, False)
    assert (p.broker_order_id, p.stop_order_id) == ("brk-entry-aaaa", "brk-stop-aaaa")
    assert sess.session_rearm_count == {}

    # TTL cancel scheduled with the default entry TTL
    out.cancel.assert_called_once_with(
        PID0, "brk-entry-aaaa", "AAAA", out.ex, ttl=ENTRY_TTL, session=sess
    )
    assert ENTRY_TTL == 60
    out.recon.assert_not_called()


async def test_accepted_retest_entry_uses_retest_ttl_and_entry_limit() -> None:
    out = await _run(ex=_executor(last="20.30"))
    cmd = out.db.find("INSERT INTO orb_commands")[0]
    assert cmd.params is not None
    payload = json.loads(cmd.params["payload"])
    assert payload["is_retest"] is True and payload["limit_price"] == "20.10"
    assert out.ex.submit_entry.await_args is not None
    intent = out.ex.submit_entry.await_args.args[0]
    assert (intent.limit_price, intent.order_type, intent.quantity) == (Decimal("20.10"), "limit", 225)
    assert not out.db.find("UPDATE orb_commands")  # submitted limit == entry limit
    out.cancel.assert_called_once_with(
        PID0, "brk-entry-aaaa", "AAAA", out.ex, ttl=RETEST_TTL, session=out.sess
    )
    assert RETEST_TTL == 600


async def test_accepted_etf_floor_sizes_at_worst_market_fill() -> None:
    # market order: worst fill = max(20.10, last 20.30 + (20.10 - 20.00)) = 20.40
    out = await _run(cand=_cand(is_etf_floor=True), ex=_executor(last="20.30"))
    pos = out.db.one("INSERT INTO orb_positions").params
    assert pos is not None
    # rshare = 20.40 - 19.00 + 0.01 = 1.41 -> q_trade = floor(250 / 1.41) = 177
    assert (pos["qty"], pos["entry"], pos["risk"]) == (177, "20.40", "247.80")
    res = out.db.one("INSERT INTO orb_reservations").params
    assert res is not None and res["cash"] == str(Decimal("20.40") * 177)
    assert out.ex.submit_entry.await_args is not None
    intent = out.ex.submit_entry.await_args.args[0]
    assert (intent.order_type, intent.limit_price, intent.quantity) == ("market", Decimal("20.10"), 177)
    assert out.sess.active_positions[PID0].is_etf_floor is True
    # ETF floor is never a "retest": TTL stays the retest TTL only via is_retest (last > limit)
    out.cancel.assert_called_once_with(
        PID0, "brk-entry-aaaa", "AAAA", out.ex, ttl=RETEST_TTL, session=out.sess
    )


async def test_accepted_stop_leg_recovered_from_full_order_when_post_omits_it() -> None:
    ex = _executor()
    ex.submit_entry = AsyncMock(return_value=SimpleNamespace(broker_order_id="brk-entry-aaaa",
                                                              stop_broker_id=""))
    ex.get_order_state_by_broker_id = AsyncMock(return_value=OrderState(
        broker_order_id="brk-entry-aaaa", client_order_id=PID0, status="filled",
        filled_qty=225, avg_price=Decimal("20.05"), stop_leg_id="brk-stop-fetched"))
    out = await _run(ex=ex)
    ex.get_order_state_by_broker_id.assert_awaited_once_with("brk-entry-aaaa")
    stop_cmd = out.db.find("INSERT INTO orb_commands")[-1]
    assert stop_cmd.params is not None
    assert json.loads(stop_cmd.params["payload"])["broker_order_id"] == "brk-stop-fetched"
    assert out.sess.active_positions[PID0].stop_order_id == "brk-stop-fetched"
    assert out.sess.session_stats == {"attempted": 1, "filled": 1}


@pytest.mark.parametrize("fallback", [None, RuntimeError("legs fetch failed")])
async def test_accepted_without_stop_leg_marks_submitted_only(fallback: Any) -> None:
    ex = _executor()
    ex.submit_entry = AsyncMock(return_value=SimpleNamespace(broker_order_id="brk-entry-aaaa"))
    if isinstance(fallback, Exception):
        ex.get_order_state_by_broker_id = AsyncMock(side_effect=fallback)
    out = await _run(ex=ex)
    assert heads(out.db)[10:] == ["UPDATE orb_positions SET"]
    assert "state='SUBMITTED'" in out.db.calls[10].sql
    p = out.sess.active_positions[PID0]
    assert p.state == ORBPositionState.SUBMITTED and p.stop_order_id == ""
    assert p.broker_order_id == "brk-entry-aaaa"
    assert out.sess.session_stats == {"attempted": 1}
    out.cancel.assert_called_once_with(
        PID0, "brk-entry-aaaa", "AAAA", ex, ttl=ENTRY_TTL, session=out.sess
    )


async def test_accepted_rearm_attempt_uses_fresh_position_id() -> None:
    sess = _sess(session_rearm_count={"AAAA": 2})
    out = await _run(sess)
    pid2 = _position_id(SID, "AAAA", 2)
    assert pid2 != PID0
    assert out.db.calls[2].params == {"pid": pid2}
    assert out.ex.submit_entry.await_args is not None
    assert out.ex.submit_entry.await_args.args[0].client_order_id == pid2
    assert list(sess.active_positions) == [pid2]
    assert sess.session_rearm_count == {"AAAA": 2}


async def test_accepted_doubtful_gate_halves_size_and_records_shadow_qty() -> None:
    sess = _sess(intel_consumer=_gate(), intel_tier={"AAAA": "doubtful"},
                 cand_snap_id="snap-1", cand_digest="digest-1")
    out = await _run(sess)
    assert out.db.one("INSERT INTO orb_positions").params is not None
    assert out.db.one("INSERT INTO orb_positions").params["qty"] == 112  # type: ignore[index]
    assert out.db.one("INSERT INTO orb_positions").params["risk"] == "123.20"  # type: ignore[index]
    akw = out.attr.call_args.kwargs
    assert akw["consumption_result"] == "GATE_DOUBTFUL"
    assert akw["intelligence_tier"] == "doubtful"
    assert (akw["baseline_quantity"], akw["actual_quantity"], akw["shadow_quantity"]) == (225, 112, 112)
    assert (akw["candidate_snapshot_id"], akw["candidate_content_digest"]) == ("snap-1", "digest-1")
    assert out.ex.submit_entry.await_args is not None
    assert out.ex.submit_entry.await_args.args[0].quantity == 112


async def test_enabled_consumer_without_gate_records_gate_tier_but_full_size() -> None:
    sess = _sess(intel_consumer=_gate(enabled=True, gate_active=False),
                 intel_tier={"AAAA": "doubtful"})
    out = await _run(sess)
    akw = out.attr.call_args.kwargs
    assert akw["consumption_result"] == "GATE_DOUBTFUL"
    assert (akw["actual_quantity"], akw["shadow_quantity"]) == (225, None)


async def test_account_without_id_falls_back_to_settings_account() -> None:
    out = await _run(account=_blocked_account(id=""))
    assert out.attr.call_args.kwargs["account_id"] == "acct-settings"


async def test_submitted_limit_differing_from_entry_limit_patches_entry_command() -> None:
    # _calculate_entry_limit returns entry_limit for every input today, so the M5 audit
    # update is only reachable with a stubbed limit.
    out = await _run(extra_patches=[
        patch.object(orb_entry, "_calculate_entry_limit", return_value=Decimal("20.08"))])
    upd = out.db.one("UPDATE orb_commands")
    assert upd.params == {"lp": "20.08", "pid": PID0}
    assert "CAST(:lp AS text)" in upd.sql and "command_type = 'ENTRY'" in upd.sql
    assert heads(out.db)[10] == "UPDATE orb_commands SET"
    assert out.ex.submit_entry.await_args is not None
    assert out.ex.submit_entry.await_args.args[0].limit_price == Decimal("20.08")
    assert json.loads(out.db.find("INSERT INTO orb_commands")[0].params["payload"])[  # type: ignore[index]
        "limit_price"] == "20.08"


async def test_entry_command_patch_failure_is_audit_only() -> None:
    db = _db()
    db.row_rules.insert(0, ("UPDATE orb_commands", RuntimeError("db down")))
    out = await _run(db=db, extra_patches=[
        patch.object(orb_entry, "_calculate_entry_limit", return_value=Decimal("20.08"))])
    out.ex.submit_entry.assert_awaited_once()
    assert out.sess.session_stats == {"attempted": 1, "filled": 1}


# ── 5. Late gate (between commit and broker POST) ─────────────────────────────


def _mutate_on_quote(fn: Any) -> AsyncMock:
    ex = _executor()

    async def _lt(*_a: Any, **_k: Any) -> dict[str, Any]:
        fn()
        return _trade("20.05")

    ex.get_latest_trade = AsyncMock(side_effect=_lt)
    return ex


@pytest.mark.parametrize("label", ["fenced", "halt_reason", "degraded", "window_closed",
                                   "kill_entries", "kill_flatten", "halted"])
async def test_late_block_aborts_before_submit(label: str) -> None:
    sess = _sess()
    kw: dict[str, Any] = {}
    expected_ks = 1
    if label == "fenced":
        kw["fenced"] = True
        expected_ks = 0
    elif label == "halt_reason":
        kw["ex"] = _mutate_on_quote(lambda: setattr(sess, "entries_halt_reason", "FLATTEN"))
        expected_ks = 0
    elif label == "degraded":
        kw["ex"] = _mutate_on_quote(lambda: sess.risk_degraded.add("RISK_MONITOR_FAILING"))
        expected_ks = 0
    elif label == "window_closed":
        sess.new_entries_open = False  # not part of the entry gate; only the late gate
        expected_ks = 0
    elif label == "kill_entries":
        kw["ks_late"] = KillSwitch(entries_halted=True)
    elif label == "kill_flatten":
        kw["ks_late"] = KillSwitch(flatten_requested=True)
    elif label == "halted":
        kw["ex"] = _mutate_on_quote(lambda: sess.halted_symbols.add("AAAA"))
    out = await _run(sess, **kw)

    assert out.result is None
    assert heads(out.db)[:10] == LOCKED_PREFIX + INSERTS
    abort = out.db.calls[10:]
    assert [c.sql.split(" WHERE")[0] for c in abort] == [
        "UPDATE orb_positions SET state='CANCELED', closed_at=now()",
        "UPDATE orb_reservations SET state='RELEASED', released_at=now()",
    ]
    assert "state IN ('RESERVED','SUBMITTED')" in abort[0].sql
    assert all(c.params == {"pid": PID0} for c in abort)
    assert out.ks_late.await_count == expected_ks
    out.ex.submit_entry.assert_not_awaited()
    out.cancel.assert_not_called()
    out.attr.assert_called_once()  # attribution was already scheduled
    assert sess.active_positions[PID0].state == ORBPositionState.CANCELED
    assert sess.session_entries == set()
    assert sess.session_rearm_count == {"AAAA": 1}
    assert sess.session_stats == {"attempted": 1, "aborted_before_submit": 1}


async def test_late_block_abort_persist_failure_still_updates_memory() -> None:
    sess = _sess(new_entries_open=False)
    db = _db()
    db.row_rules.insert(0, ("SET state='CANCELED'", RuntimeError("db down")))
    out = await _run(sess, db=db)
    assert sess.active_positions[PID0].state == ORBPositionState.CANCELED
    assert sess.session_entries == set() and sess.session_rearm_count == {"AAAA": 1}
    assert sess.session_stats == {"attempted": 1, "aborted_before_submit": 1}
    out.ex.submit_entry.assert_not_awaited()


# ── 6. Broker rejection and lost acknowledgement ──────────────────────────────


def _http_error(status: int, message: str) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://paper.invalid/v2/orders")
    resp = httpx.Response(status, json={"message": message}, request=req)
    return httpx.HTTPStatusError(message, request=req, response=resp)


@pytest.mark.parametrize(
    ("status", "message", "halt"),
    [
        (403, "insufficient buying power", False),
        (422, "invalid limit price", False),
        (403, "asset AAAA is halted", True),
    ],
)
async def test_definitive_broker_rejection_marks_rejected(status: int, message: str, halt: bool) -> None:
    ex = _executor()
    ex.submit_entry = AsyncMock(side_effect=_http_error(status, message))
    out = await _run(ex=ex)
    ex.get_order_state.assert_awaited_once_with(PID0)
    tail = out.db.calls[10:]
    assert [c.sql.split(" WHERE")[0] for c in tail[:2]] == [
        "UPDATE orb_positions SET state='REJECTED', closed_at=now()",
        "UPDATE orb_reservations SET state='RELEASED', released_at=now()",
    ]
    assert len(tail) == 3
    assert tail[2].sql.startswith("UPDATE orb_commands SET terminal_state=:ts")
    assert "command_type='ENTRY'" in tail[2].sql
    assert all(c.params == {"pid": PID0} for c in tail[:2])
    assert tail[2].params["pid"] == PID0
    assert tail[2].params["ts"].startswith("REJECTED:")
    assert tail[2].params["status"] == status
    assert message in tail[2].params["body"]
    assert tail[0].txn == tail[1].txn == tail[2].txn
    sess = out.sess
    assert sess.active_positions[PID0].state == ORBPositionState.REJECTED
    assert sess.session_entries == {"AAAA"}  # symbol stays blocked for the session
    assert sess.session_stats == {"attempted": 1, "rejected": 1}
    assert ("AAAA" in sess.suspected_halts) is halt
    assert sess.session_rearm_count == {}
    out.recon.assert_not_called()
    out.cancel.assert_not_called()


def _lost_ack_assertions(out: Outcome) -> None:
    tail = out.db.calls[10:]
    assert [c.sql for c in tail] == ["UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid"]
    assert tail[0].params == {"pid": PID0} and tail[0].begin
    out.recon.assert_called_once_with(PID0, out.ex, session=out.sess)
    sess = out.sess
    assert sess.active_positions[PID0].state == ORBPositionState.RECOVERING  # mirrors the DB
    assert sess.session_entries == {"AAAA"}
    assert sess.session_stats == {"attempted": 1}
    out.cancel.assert_not_called()


async def test_lost_ack_on_transport_error_recovers_via_reconcile() -> None:
    ex = _executor()
    ex.submit_entry = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
    out = await _run(ex=ex)
    ex.get_order_state.assert_not_awaited()
    _lost_ack_assertions(out)


async def test_lost_ack_on_server_error() -> None:
    ex = _executor()
    ex.submit_entry = AsyncMock(side_effect=_http_error(500, "internal"))
    out = await _run(ex=ex)
    ex.get_order_state.assert_not_awaited()
    _lost_ack_assertions(out)


async def test_4xx_but_order_exists_at_broker_is_a_lost_ack() -> None:
    ex = _executor()
    ex.submit_entry = AsyncMock(side_effect=_http_error(422, "duplicate client_order_id"))
    ex.get_order_state = AsyncMock(return_value=OrderState(
        broker_order_id="brk-entry-aaaa", client_order_id=PID0, status="new", filled_qty=0,
        avg_price=None))
    out = await _run(ex=ex)
    ex.get_order_state.assert_awaited_once_with(PID0)
    _lost_ack_assertions(out)


async def test_4xx_with_failing_order_lookup_is_a_lost_ack() -> None:
    ex = _executor()
    ex.submit_entry = AsyncMock(side_effect=_http_error(403, "insufficient buying power"))
    ex.get_order_state = AsyncMock(side_effect=RuntimeError("lookup failed"))
    out = await _run(ex=ex)
    _lost_ack_assertions(out)


async def test_bracket_bookkeeping_failure_after_post_is_a_lost_ack() -> None:
    # The POST succeeded but recording it failed: the same except path schedules recovery.
    db = _db()
    db.row_rules.insert(0, ("state='SUBMITTED', broker_order_id=:oid", RuntimeError("db blip")))
    ex = _executor()
    out = await _run(db=db, ex=ex)
    ex.submit_entry.assert_awaited_once()
    assert heads(db)[10:] == ["UPDATE orb_positions SET", "UPDATE orb_positions SET"]
    assert db.calls[-1].sql == "UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid"
    out.recon.assert_called_once_with(PID0, ex, session=out.sess)
    assert out.sess.session_stats == {"attempted": 1}


# ── 7. Session threading ─────────────────────────────


async def test_every_rejection_threads_the_session() -> None:
    """CLAUDE.md threading rule: every _persist_signal_rejection call passes session=."""
    out = await _run(cand=_cand(is_bullish=False))
    assert out.rej.await_args is not None and out.rej.await_args.kwargs == {"session": out.sess}
    out2 = await _run(cutoff=True)
    assert out2.rej.await_args is not None and out2.rej.await_args.kwargs == {"session": out2.sess}


async def test_insert_entry_to_db_uses_the_passed_session() -> None:
    """_insert_entry_to_db gets session=: the signal id uses the session's own feed, the
    same id attribution records (no dependence on the worker global)."""
    sess = _sess(resolved_feed="sip")
    worker_sess = _sess(resolved_feed="iex")
    out = await _run(sess, extra_patches=[patch("app.orb_worker._session", worker_sess)])
    sig_insert = out.db.one("INSERT INTO orb_signals").params
    assert sig_insert is not None
    expected = alt_orb.signal_id(SDATE, "AAAA", TRIG_TIME, Decimal("20.00"), "sip")
    assert sig_insert["id"] == expected
    assert out.attr.call_args.kwargs["signal_id"] == expected
    # no worker session needed (fire-and-forget safe)
    await _run(_sess(), extra_patches=[patch("app.orb_worker._session", None)])


async def test_unusable_effective_equity_disables_the_risk_budget_cap() -> None:
    # real allocate() always returns a Decimal; only a stubbed allocation reaches this
    alloc = SimpleNamespace(quantity=300, binding_constraint="q_trade", effective_equity="n/a")
    out = await _run(extra_patches=[
        patch("app.research.orb_portfolio.allocate", return_value=alloc)])
    assert out.ex.submit_entry.await_args is not None
    assert out.ex.submit_entry.await_args.args[0].quantity == 300
    cap = out.attr.call_args.kwargs["lever_effects"][-1]
    assert cap == {"lever_id": "risk_budget_cap", "source": "rule", "mode": "active",
                   "applied": False, "qty_before": 300, "qty_after": 300, "factor": None,
                   "detail": "cap=300"}
    assert out.db.one("INSERT INTO orb_positions").params["risk"] == "330.00"  # type: ignore[index]
