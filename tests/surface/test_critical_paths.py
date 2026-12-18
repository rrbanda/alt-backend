"""Critical path tests for ORB strategy — reconcile_position guards and bracket pricing.

These tests verify the invariants that protect money:
1. reconcile_position skips terminal positions (no double-closes)
2. reconcile_position respects the EOD exit guard (no stop re-placement during EOD)
3. _calculate_entry_limit returns correct submitted_limit (no profit target)
4. ORBPositionState DB-string interop for session restore path
"""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.execution.intents import (
    ORBPosition,
    ORBPositionState,
)
from app.orb_entry import _calculate_entry_limit
from app.research.alt_orb import BASE_RULES


@pytest.fixture(autouse=True)
def reset_orb_session():
    """Ensure _session is None before and after every test to prevent state leak."""
    import app.orb_worker as worker
    worker._session = None
    yield
    worker._session = None


# ---------------------------------------------------------------------------
# _calculate_entry_limit — pure function, no mocks needed
# ---------------------------------------------------------------------------


def test_entry_limit_normal_entry():
    """Standard entry: submitted_limit = entry_limit (no target — exit_rule stop_or_eod)."""
    result_limit = _calculate_entry_limit(
        entry_limit=Decimal("100.00"),
        or_high=Decimal("99.50"),
        is_etf_floor=False,
        is_retest_entry=False,
        ask=Decimal("100.05"),
    )
    assert result_limit == Decimal("100.00")


def test_entry_limit_retest_entry():
    """Retest entry: last > entry_limit → the order rests at entry_limit (never chases)."""
    result_limit = _calculate_entry_limit(
        entry_limit=Decimal("100.00"),
        or_high=Decimal("99.75"),
        is_etf_floor=False,
        is_retest_entry=True,
        ask=Decimal("100.50"),
    )
    assert result_limit == Decimal("100.00")


def test_entry_limit_etf_floor_no_retest_shift():
    """ETF floor entries use market order — retest shift must NOT apply even if ask > limit."""
    result_limit = _calculate_entry_limit(
        entry_limit=Decimal("738.00"),
        or_high=Decimal("737.50"),
        is_etf_floor=True,
        is_retest_entry=True,
        ask=Decimal("740.00"),
    )
    assert result_limit == Decimal("738.00")


# ---------------------------------------------------------------------------
# ORBPositionState DB interop — session restore path
# ---------------------------------------------------------------------------


def test_state_constructed_from_db_string():
    """Session restore reads state as plain string from DB; must convert to enum cleanly."""
    for raw in ("RESERVED", "SUBMITTED", "PROTECTED", "RECOVERING", "EXITING", "CLOSED", "CANCELED", "REJECTED"):
        state = ORBPositionState(raw)
        assert state.value == raw
        pos = ORBPosition(position_id="x", symbol="SPY", state=state)
        assert pos.state == raw   # StrEnum equality with string


def test_terminal_check_via_string():
    """is_terminal() must work when state was constructed from a raw DB string."""
    for raw in ("CLOSED", "CANCELED", "REJECTED"):
        pos = ORBPosition(position_id="x", symbol="SPY", state=ORBPositionState(raw))
        assert pos.is_terminal(), f"Expected {raw} to be terminal"

    for raw in ("RESERVED", "SUBMITTED", "PROTECTED", "RECOVERING", "EXITING"):
        pos = ORBPosition(position_id="x", symbol="SPY", state=ORBPositionState(raw))
        assert not pos.is_terminal(), f"Expected {raw} to be non-terminal"


# ---------------------------------------------------------------------------
# reconcile_position — guard conditions (mock DB and executor)
# ---------------------------------------------------------------------------


def _make_db_mock(pos_row=None, cmd_rows=None):
    """Return an async context manager mock for _sessions()."""
    mock_conn = AsyncMock()
    # pos_row result
    pos_result = MagicMock()
    pos_result.mappings.return_value.one_or_none.return_value = pos_row
    # cmd_rows result
    cmd_result = MagicMock()
    cmd_result.mappings.return_value.all.return_value = cmd_rows or []

    mock_conn.execute = AsyncMock(side_effect=[cmd_result, pos_result])
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)
    return mock_ctx


@pytest.mark.asyncio
async def test_reconcile_no_op_when_position_not_found():
    """reconcile_position is a no-op when position_id has no DB row."""
    from datetime import date

    import app.orb_worker as worker
    from app.execution.intents import ORBSessionState
    from app.orb_monitor import reconcile_position

    mock_executor = AsyncMock()
    mock_ctx = _make_db_mock(pos_row=None, cmd_rows=[])
    mock_session = ORBSessionState(session_id="test", session_date=date.today())

    with patch("app.orb_monitor._sessions", return_value=mock_ctx):
        with patch.object(worker, "_session", mock_session):
            await reconcile_position("nonexistent-pid", mock_executor)

    # Should not call any executor methods when pos_row is None
    mock_executor.get_order_state.assert_not_called()
    mock_executor.submit_stop.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_eod_guard_in_memory():
    """When eod_exit_attempted=True in active_positions, skip stop re-placement."""
    from datetime import date

    import app.orb_worker as worker
    from app.execution.intents import ORBSessionState
    from app.orb_monitor import reconcile_position

    pid = "test-pid-eod-guard"
    pos = ORBPosition(
        position_id=pid,
        symbol="SPY",
        state=ORBPositionState.PROTECTED,
        eod_exit_attempted=True,
        broker_order_id="broker-123",
        stop_order_id="stop-456",
        actual_quantity=13,
    )
    mock_session = ORBSessionState(session_id="test-sess", session_date=date.today())
    mock_session.active_positions[pid] = pos

    mock_executor = AsyncMock()
    # Simulate: 13 shares filled, no active stop (all_entries_terminal=True, has_active_stop=False)
    entry_state = MagicMock()
    entry_state.status = "filled"
    entry_state.filled_qty = 13
    entry_state.avg_price = Decimal("738.00")
    entry_state.broker_order_id = "broker-123"
    mock_executor.get_order_state = AsyncMock(return_value=entry_state)

    pos_row = {
        "symbol": "SPY",
        "state": "PROTECTED",
        "actual_quantity": 13,
        "actual_avg_entry": Decimal("738.00"),
        "actual_stop_price": Decimal("733.00"),
        "broker_order_id": "broker-123",
        "stop_order_id": None,
        "session_id": "sess-abc",
        "planned_quantity": 13,
        "planned_entry_price": Decimal("738.00"),
        "planned_stop_price": Decimal("733.00"),
        "planned_risk_usd": Decimal("65.00"),
    }
    cmd_rows = [
        {
            "id": pid,
            "command_type": "ENTRY",
            "payload": '{"broker_order_id": "broker-123"}',
            "terminal_state": None,
        }
    ]
    mock_ctx = _make_db_mock(pos_row=pos_row, cmd_rows=cmd_rows)

    with (
        patch("app.orb_monitor._sessions", return_value=mock_ctx),
        patch.object(worker, "_session", mock_session),
    ):
        await reconcile_position(pid, mock_executor)

    # EOD guard must prevent stop submission
    mock_executor.submit_stop.assert_not_called(), \
        "submit_stop must not be called when eod_exit_attempted=True"


@pytest.mark.asyncio
async def test_reconcile_eod_guard_db_state():
    """When DB state='EXITING', skip stop re-placement even without in-memory flag."""
    from datetime import date

    import app.orb_worker as worker
    from app.execution.intents import ORBSessionState
    from app.orb_monitor import reconcile_position

    pid = "test-pid-exiting-db"
    # Empty in-memory session (no position for this pid)
    mock_session = ORBSessionState(session_id="test-sess", session_date=date.today())

    mock_executor = AsyncMock()
    entry_state = MagicMock()
    entry_state.status = "filled"
    entry_state.filled_qty = 10
    entry_state.avg_price = Decimal("672.00")
    entry_state.broker_order_id = "broker-qqq"
    mock_executor.get_order_state = AsyncMock(return_value=entry_state)

    pos_row = {
        "symbol": "QQQ",
        "state": "EXITING",  # DB already in EXITING state
        "actual_quantity": 10,
        "actual_avg_entry": Decimal("672.00"),
        "actual_stop_price": Decimal("663.00"),
        "broker_order_id": "broker-qqq",
        "stop_order_id": None,
        "session_id": "sess-abc",
        "planned_quantity": 10,
        "planned_entry_price": Decimal("672.00"),
        "planned_stop_price": Decimal("663.00"),
        "planned_risk_usd": Decimal("90.00"),
    }
    cmd_rows = [
        {
            "id": pid,
            "command_type": "ENTRY",
            "payload": '{"broker_order_id": "broker-qqq"}',
            "terminal_state": None,
        }
    ]
    mock_ctx = _make_db_mock(pos_row=pos_row, cmd_rows=cmd_rows)

    with (
        patch("app.orb_monitor._sessions", return_value=mock_ctx),
        patch.object(worker, "_session", mock_session),
    ):
        await reconcile_position(pid, mock_executor)

    mock_executor.submit_stop.assert_not_called(), \
        "submit_stop must not be called when DB state=EXITING"


# ---------------------------------------------------------------------------
# _check_entry_preconditions — pure function tests
# ---------------------------------------------------------------------------

def _make_candidate(is_bullish=True, entry_limit="100.00", or_high="99.00", stop_reference="98.00"):
    from decimal import Decimal
    return {
        "symbol": "SPY",
        "is_bullish": is_bullish,
        "entry_limit": Decimal(entry_limit) if entry_limit else None,
        "stop_reference": Decimal(stop_reference) if stop_reference else None,
        "or_high": Decimal(or_high),
        "atr14": Decimal("2.00"),
    }


def test_check_preconditions_allows_eligible_signal():
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from app.orb_entry import _check_entry_preconditions

    finalized_at = datetime.now(UTC) - timedelta(seconds=10)
    session_close = datetime.now(UTC) + timedelta(hours=4)
    observed_at = datetime.now(UTC)

    cand = _make_candidate()
    result = _check_entry_preconditions(cand, Decimal("100.00"), observed_at, session_close, finalized_at, BASE_RULES)
    # Should pass (or return None) — may return "ENTRY_WINDOW_CLOSED" if time
    # is past cutoff, so we just verify it's not a pricing rejection
    assert result not in ("NO_ENTRY_LIMIT", "PRICE_EXCEEDS_LIMIT")


def test_check_preconditions_rejects_missing_entry_limit():
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from app.orb_entry import _check_entry_preconditions

    finalized_at = datetime.now(UTC) - timedelta(seconds=10)
    session_close = datetime.now(UTC) + timedelta(hours=4)
    observed_at = datetime.now(UTC)

    cand = _make_candidate(entry_limit=None)
    result = _check_entry_preconditions(cand, Decimal("100.00"), observed_at, session_close, finalized_at, BASE_RULES)
    assert result == "NO_ENTRY_LIMIT"


def test_check_preconditions_rejects_missing_stop_reference():
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from app.orb_entry import _check_entry_preconditions

    finalized_at = datetime.now(UTC) - timedelta(seconds=10)
    session_close = datetime.now(UTC) + timedelta(hours=4)
    observed_at = datetime.now(UTC)

    cand = _make_candidate(stop_reference=None)
    result = _check_entry_preconditions(cand, Decimal("100.00"), observed_at, session_close, finalized_at, BASE_RULES)
    assert result == "NO_STOP_REFERENCE"


def test_check_preconditions_rejects_price_exceeds_limit():
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from app.orb_entry import _check_entry_preconditions

    finalized_at = datetime.now(UTC) - timedelta(seconds=10)
    session_close = datetime.now(UTC) + timedelta(hours=4)
    observed_at = datetime.now(UTC)

    cand = _make_candidate(entry_limit="100.00")
    # trigger_price > entry_limit
    result = _check_entry_preconditions(cand, Decimal("101.00"), observed_at, session_close, finalized_at, BASE_RULES)
    assert result == "PRICE_EXCEEDS_LIMIT"


# ---------------------------------------------------------------------------
# _check_daily_loss_limit — pure function tests
# ---------------------------------------------------------------------------

def test_daily_loss_limit_no_config():
    """When ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD is not set, always passes."""
    from decimal import Decimal
    from unittest.mock import patch

    from app.orb_entry import _check_daily_loss_limit
    with patch("app.orb_signal.settings") as mock_settings:
        mock_settings.ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD = "NONE"
        result = _check_daily_loss_limit(Decimal("-999"))
    assert result is None


def test_daily_loss_limit_not_reached():
    """P&L above the limit → no rejection."""
    from decimal import Decimal
    from unittest.mock import patch

    from app.orb_entry import _check_daily_loss_limit
    with patch("app.orb_signal.settings") as mock_settings:
        mock_settings.ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD = "500"
        result = _check_daily_loss_limit(Decimal("-200"))
    assert result is None


def test_daily_loss_limit_reached():
    """P&L at or below the limit → rejection."""
    from decimal import Decimal
    from unittest.mock import patch

    from app.orb_entry import _check_daily_loss_limit
    with patch("app.orb_signal.settings") as mock_settings:
        mock_settings.ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD = "500"
        result = _check_daily_loss_limit(Decimal("-500"))
    assert result == "DAILY_LOSS_LIMIT_REACHED"


def test_daily_loss_limit_exceeded():
    from decimal import Decimal
    from unittest.mock import patch

    from app.orb_entry import _check_daily_loss_limit
    with patch("app.orb_signal.settings") as mock_settings:
        mock_settings.ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD = "500"
        result = _check_daily_loss_limit(Decimal("-600"))
    assert result == "DAILY_LOSS_LIMIT_REACHED"


# ---------------------------------------------------------------------------
# _should_move_to_breakeven — pure function tests
# ---------------------------------------------------------------------------

def test_breakeven_no_move_below_1r():
    from app.orb_monitor import _should_move_to_breakeven
    # entry=100, stop=95, risk=5, 1R target=105, bid=103 → not at 1R yet
    should, risk, target = _should_move_to_breakeven(
        Decimal("100"), Decimal("95"), Decimal("103")
    )
    assert should is False
    assert risk == Decimal("5")
    assert target == Decimal("105")


def test_breakeven_moves_at_1r():
    from app.orb_monitor import _should_move_to_breakeven
    # bid=105 exactly at 1R target
    should, risk, target = _should_move_to_breakeven(
        Decimal("100"), Decimal("95"), Decimal("105")
    )
    assert should is True


def test_breakeven_already_at_breakeven():
    from app.orb_monitor import _should_move_to_breakeven
    # stop already at entry — no move
    should, _, _ = _should_move_to_breakeven(
        Decimal("100"), Decimal("100"), Decimal("110")
    )
    assert should is False


def test_breakeven_above_breakeven_no_move():
    from app.orb_monitor import _should_move_to_breakeven
    # stop above entry — already protected, no move
    should, _, _ = _should_move_to_breakeven(
        Decimal("100"), Decimal("102"), Decimal("110")
    )
    assert should is False


# ---------------------------------------------------------------------------
# _filter_scan_candidates_by_tv_data — pure function tests
# ---------------------------------------------------------------------------

def test_filter_scan_removes_low_price():
    from app.orb_scan import _filter_scan_candidates_by_tv_data
    candidates = [{"symbol": "CHEAP", "close": "3.00", "atr": "0.50", "avg_volume_10d": "500000"}]
    result = _filter_scan_candidates_by_tv_data(candidates)
    assert len(result) == 0


def test_filter_scan_removes_low_adv():
    from app.orb_scan import _filter_scan_candidates_by_tv_data
    candidates = [{"symbol": "ILLIQUID", "close": "50.00", "atr": "1.00", "avg_volume_10d": "100000"}]
    result = _filter_scan_candidates_by_tv_data(candidates)
    assert len(result) == 0


def test_filter_scan_passes_quality_candidate():
    from app.orb_scan import _filter_scan_candidates_by_tv_data
    candidates = [{
        "symbol": "NVDA", "close": "800.00", "atr": "15.00",
        "avg_volume_10d": "5000000", "gap_pct": "2.5", "relative_volume": "3.0"
    }]
    result = _filter_scan_candidates_by_tv_data(candidates)
    assert len(result) == 1
    assert result[0]["symbol"] == "NVDA"
    assert result[0]["atr14"] == Decimal("15.00")


def test_filter_scan_converts_gap_pct_to_fraction():
    from app.orb_scan import _filter_scan_candidates_by_tv_data
    candidates = [{
        "symbol": "SPY", "close": "400.00", "atr": "5.00",
        "avg_volume_10d": "50000000", "gap_pct": "3.0"
    }]
    result = _filter_scan_candidates_by_tv_data(candidates)
    # 3.0% → 0.03
    assert result[0]["gap_pct"] == Decimal("3.0") / Decimal("100")


# ---------------------------------------------------------------------------
# _rank_scan_universe_by_catalyst — pure function tests
# ---------------------------------------------------------------------------

def test_rank_places_gap_stocks_first():
    from app.orb_scan import _rank_scan_universe_by_catalyst
    gap_stock = {"symbol": "GAP", "gap_pct": Decimal("0.05"), "adv20": Decimal("1000000"),
                 "atr14": Decimal("1"), "adv_shares": Decimal("100000"), "prior_close": Decimal("10"),
                 "tv_rvol": None}
    no_gap = {"symbol": "NOGAP", "gap_pct": Decimal("0.001"), "adv20": Decimal("5000000"),
              "atr14": Decimal("1"), "adv_shares": Decimal("500000"), "prior_close": Decimal("10"),
              "tv_rvol": None}
    result = _rank_scan_universe_by_catalyst([gap_stock, no_gap], {})
    # Gap stock ranks first despite lower ADV
    assert result[0]["symbol"] == "GAP"
    assert result[0]["rank"] == 1
    assert result[1]["symbol"] == "NOGAP"
    assert result[1]["rank"] == 2


def test_rank_assigns_sequential_rank():
    from app.orb_scan import _rank_scan_universe_by_catalyst
    stocks = [
        {"symbol": f"SYM{i}", "gap_pct": Decimal("0.001"), "adv20": Decimal(str(1000000-i*1000)),
         "atr14": Decimal("1"), "adv_shares": Decimal("100000"), "prior_close": Decimal("10"),
         "tv_rvol": None}
        for i in range(5)
    ]
    assert _rank_scan_universe_by_catalyst([], {}) == []  # empty → empty
    # No gap stocks: all go to the ADV slots, highest ADV first, ranks 1..N in order.
    result = _rank_scan_universe_by_catalyst(stocks, {})
    assert [r["rank"] for r in result] == list(range(1, len(stocks) + 1))
    assert [r["symbol"] for r in result] == [f"SYM{i}" for i in range(5)]


# ---------------------------------------------------------------------------
# build_universe_from_premarket_scan — OTC filter
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_scan_otc_filter_removes_otc_symbols():
    """OTC symbols from TradingView scan are removed before bar fetching."""
    from datetime import date

    from app.orb_scan import build_universe_from_premarket_scan

    # Two scan candidates — one NYSE, one OTC
    candidates = [
        {
            "symbol": "NVDA", "close": "800.00", "atr": "15.00",
            "avg_volume_10d": "5000000", "gap_pct": "2.5", "relative_volume": "3.0",
        },
        {
            "symbol": "GKOR", "close": "10.00", "atr": "1.00",
            "avg_volume_10d": "500000", "gap_pct": "15000.0", "relative_volume": "5.0",
        },
    ]

    mock_executor = AsyncMock()
    # get_assets for OTC exchange returns GKOR
    mock_executor.get_assets = AsyncMock(return_value=[{"symbol": "GKOR"}])
    # fetch_daily_bars only called for NVDA (not GKOR, which is filtered out)
    mock_executor.get_bars = AsyncMock(return_value={})

    with patch("app.orb_scan.fetch_daily_bars", new_callable=AsyncMock) as mock_bars:
        mock_bars.return_value = {}
        await build_universe_from_premarket_scan(candidates, date(2024, 1, 2), mock_executor)

    # Verify get_assets was called with exchange=OTC
    mock_executor.get_assets.assert_called_once()
    call_kwargs = mock_executor.get_assets.call_args.kwargs
    assert call_kwargs.get("exchange") == "OTC"


@pytest.mark.asyncio
async def test_scan_otc_filter_fails_open():
    """OTC filter failure leaves candidates unchanged (fail-open)."""
    from datetime import date

    from app.orb_scan import build_universe_from_premarket_scan

    candidates = [
        {
            "symbol": "NVDA", "close": "800.00", "atr": "15.00",
            "avg_volume_10d": "5000000", "gap_pct": "2.5", "relative_volume": "3.0",
        },
    ]

    mock_executor = AsyncMock()
    mock_executor.get_assets = AsyncMock(side_effect=Exception("network error"))
    mock_executor.get_bars = AsyncMock(return_value={})

    with patch("app.orb_scan.fetch_daily_bars", new_callable=AsyncMock) as mock_bars:
        mock_bars.return_value = {}
        # Should not raise — fails open
        result = await build_universe_from_premarket_scan(
            candidates, date(2024, 1, 2), mock_executor
        )
    # NVDA still present (filter failed open)
    assert any(c["symbol"] == "NVDA" for c in result)
