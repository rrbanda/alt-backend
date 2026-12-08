"""Tests for new helper functions extracted during the orb_worker.py module split.

Covers pure functions first (no I/O), then async functions with mocks.
All tests are isolated — no DB or live Alpaca required.
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState


# ---------------------------------------------------------------------------
# _check_entry_preconditions — pure, no I/O
# ---------------------------------------------------------------------------


def _make_candidate(entry_limit: str = "100.00", or_high: str = "99.75") -> dict:
    return {
        "symbol": "SPY",
        "entry_limit": Decimal(entry_limit),
        "or_high": Decimal(or_high),
        "or_low": Decimal("97.00"),
        "stop_reference": Decimal("95.00"),
        "atr14": Decimal("2.00"),
        "is_bullish": True,
        "is_etf_floor": False,
        "rvol": Decimal("1.5"),
        "or_volume": 100000,
    }


def _now_et_offset(hours: float = 0.0) -> datetime:
    """Return a datetime during the entry window (10:30 AM ET ≈ 15:30 UTC)."""
    base = datetime(2026, 12, 4, 15, 30, 0, tzinfo=UTC)
    return base + timedelta(hours=hours)


@pytest.fixture()
def good_signal_times():
    observed = _now_et_offset(0)
    session_close = _now_et_offset(5)   # 5h from now
    finalized = _now_et_offset(-0.5)    # 30 min ago
    return observed, session_close, finalized


def test_preconditions_pass_on_valid_signal(good_signal_times):
    from app.orb_entry import _check_entry_preconditions
    observed, session_close, finalized = good_signal_times
    cand = _make_candidate()
    # trigger_price at or slightly above entry_limit is the happy path
    result = _check_entry_preconditions(cand, Decimal("100.00"), observed, session_close, finalized)
    assert result is None


def test_preconditions_entry_cutoff_exceeded():
    from app.orb_entry import _check_entry_preconditions
    observed = _now_et_offset(0)
    session_close = _now_et_offset(0.1)   # only 6 minutes away — past the 30-min cutoff
    finalized = _now_et_offset(-1)
    cand = _make_candidate()
    result = _check_entry_preconditions(cand, Decimal("100.00"), observed, session_close, finalized)
    assert result is not None
    assert "WINDOW" in result or "CUTOFF" in result or "cutoff" in result.lower()


def test_preconditions_no_entry_limit():
    from app.orb_entry import _check_entry_preconditions
    observed = _now_et_offset(0)
    session_close = _now_et_offset(5)
    finalized = _now_et_offset(-0.5)
    cand = _make_candidate()
    del cand["entry_limit"]
    result = _check_entry_preconditions(cand, Decimal("100.10"), observed, session_close, finalized)
    assert result == "NO_ENTRY_LIMIT"


def test_preconditions_price_exceeds_limit():
    from app.orb_entry import _check_entry_preconditions
    observed = _now_et_offset(0)
    session_close = _now_et_offset(5)
    finalized = _now_et_offset(-0.5)
    cand = _make_candidate(entry_limit="100.00")
    # trigger well above limit
    result = _check_entry_preconditions(cand, Decimal("115.00"), observed, session_close, finalized)
    assert result == "PRICE_EXCEEDS_LIMIT"


# ---------------------------------------------------------------------------
# _check_daily_loss_limit — pure, reads settings
# ---------------------------------------------------------------------------


def test_daily_loss_limit_no_limit_configured():
    from app.orb_entry import _check_daily_loss_limit
    with patch("app.orb_signal.settings") as mock_settings:
        mock_settings.ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD = "NONE"
        result = _check_daily_loss_limit(Decimal("-999"))
    assert result is None   # no limit configured → allow


def test_daily_loss_limit_below_threshold_passes():
    from app.orb_entry import _check_daily_loss_limit
    with patch("app.orb_signal.settings") as mock_settings:
        mock_settings.ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD = "500"
        result = _check_daily_loss_limit(Decimal("-200"))
    assert result is None


def test_daily_loss_limit_at_threshold_blocks():
    from app.orb_entry import _check_daily_loss_limit
    with patch("app.orb_signal.settings") as mock_settings:
        mock_settings.ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD = "500"
        result = _check_daily_loss_limit(Decimal("-500"))
    assert result is not None
    assert "LOSS" in result.upper() or "LIMIT" in result.upper()


def test_daily_loss_limit_above_threshold_blocks():
    from app.orb_entry import _check_daily_loss_limit
    with patch("app.orb_signal.settings") as mock_settings:
        mock_settings.ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD = "500"
        result = _check_daily_loss_limit(Decimal("-600"))
    assert result is not None


def test_daily_loss_limit_positive_pnl_always_passes():
    from app.orb_entry import _check_daily_loss_limit
    with patch("app.orb_signal.settings") as mock_settings:
        mock_settings.ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD = "500"
        result = _check_daily_loss_limit(Decimal("100"))
    assert result is None


# ---------------------------------------------------------------------------
# _calculate_bracket_pricing — pure
# ---------------------------------------------------------------------------


def test_bracket_pricing_normal_entry():
    from app.orb_entry import _calculate_bracket_pricing
    submitted, target = _calculate_bracket_pricing(
        entry_limit=Decimal("100.00"),
        stop_ref=Decimal("95.00"),
        or_high=Decimal("99.75"),
        is_etf_floor=False,
        is_retest_entry=False,
        ask=Decimal("100.05"),
    )
    assert submitted == Decimal("100.00")
    # risk = 100 - 95 + COST_RESERVE(0.01) = 5.01; target = 100 + 2*5.01 = 110.02
    assert target == Decimal("110.02") or (target is not None and target > Decimal("109"))


def test_bracket_pricing_retest_shifts_limit():
    from app.orb_entry import _calculate_bracket_pricing
    submitted, target = _calculate_bracket_pricing(
        entry_limit=Decimal("100.00"),
        stop_ref=Decimal("95.00"),
        or_high=Decimal("99.75"),
        is_etf_floor=False,
        is_retest_entry=True,
        ask=Decimal("101.00"),
    )
    # atr_buffer = 100.00 - 99.75 = 0.25; submitted = ask + 0.25 = 101.25
    assert submitted > Decimal("100.00")
    assert submitted == Decimal("101.25")


def test_bracket_pricing_etf_floor_no_retest_shift():
    from app.orb_entry import _calculate_bracket_pricing
    submitted, target = _calculate_bracket_pricing(
        entry_limit=Decimal("738.00"),
        stop_ref=Decimal("733.00"),
        or_high=Decimal("737.75"),
        is_etf_floor=True,
        is_retest_entry=False,
        ask=Decimal("740.00"),
    )
    # ETF floor does not shift even if ask > limit
    assert submitted == Decimal("738.00")


def test_bracket_pricing_zero_risk_no_target():
    """When stop == entry, risk = COST_RESERVE_PER_SHARE only — a small cost-only target is computed."""
    from app.orb_entry import _calculate_bracket_pricing
    from app.research.orb_portfolio import COST_RESERVE_PER_SHARE
    from app.research.alt_orb import RULE_MANIFEST, tick_round_down
    submitted, target = _calculate_bracket_pricing(
        entry_limit=Decimal("100.00"),
        stop_ref=Decimal("100.00"),   # stop at entry = zero theoretical risk
        or_high=Decimal("99.75"),
        is_etf_floor=False,
        is_retest_entry=False,
        ask=Decimal("100.05"),
    )
    # risk = 0 + COST_RESERVE_PER_SHARE = 0.01; target = 100.00 + 2.0 * 0.01 = 100.02
    expected = tick_round_down(Decimal("100.00") + RULE_MANIFEST["profit_target_r"][0] * COST_RESERVE_PER_SHARE)
    assert target == expected


# ---------------------------------------------------------------------------
# _check_symbol_exclusion — async, mocked executor
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_symbol_exclusion_no_holding_allows():
    from app.orb_entry import _check_symbol_exclusion
    mock_executor = AsyncMock()
    mock_executor.get_symbol_holding = AsyncMock(return_value=None)
    result = await _check_symbol_exclusion("SPY", "sess-abc", mock_executor)
    assert result is True


@pytest.mark.asyncio
async def test_symbol_exclusion_unrelated_holding_blocks():
    from app.orb_entry import _check_symbol_exclusion
    mock_executor = AsyncMock()
    mock_executor.get_symbol_holding = AsyncMock(return_value=50)  # holds 50 shares

    mock_db = AsyncMock()
    mock_db.scalar = AsyncMock(return_value=0)  # ORB doesn't own it
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    with patch("app.orb_signal._sessions", return_value=mock_ctx):
        result = await _check_symbol_exclusion("SPY", "sess-abc", mock_executor)
    assert result is False


@pytest.mark.asyncio
async def test_symbol_exclusion_orb_owned_allows():
    from app.orb_entry import _check_symbol_exclusion
    mock_executor = AsyncMock()
    mock_executor.get_symbol_holding = AsyncMock(return_value=13)  # holds shares

    mock_db = AsyncMock()
    mock_db.scalar = AsyncMock(return_value=1)  # ORB owns it
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    with patch("app.orb_signal._sessions", return_value=mock_ctx):
        result = await _check_symbol_exclusion("SPY", "sess-abc", mock_executor)
    assert result is True


@pytest.mark.asyncio
async def test_symbol_exclusion_broker_error_fails_open():
    from app.orb_entry import _check_symbol_exclusion
    mock_executor = AsyncMock()
    mock_executor.get_symbol_holding = AsyncMock(side_effect=Exception("network error"))
    result = await _check_symbol_exclusion("SPY", "sess-abc", mock_executor)
    assert result is True  # fail-open: allow entry when check fails


# ---------------------------------------------------------------------------
# _accumulate_fill_data — async, mocked executor
# ---------------------------------------------------------------------------

def _make_cmd(cmd_id: str, ctype: str, broker_id: str = "") -> dict:
    return {
        "id": cmd_id,
        "command_type": ctype,
        "payload": json.dumps({"broker_order_id": broker_id}) if broker_id else "{}",
        "terminal_state": None,
    }


def _make_order_state(status: str, filled: int = 0, avg: str = "0") -> MagicMock:
    os = MagicMock()
    os.status = status
    os.filled_qty = filled
    os.avg_price = Decimal(avg) if avg != "0" else None
    os.broker_order_id = "stop-broker-id"
    return os


@pytest.mark.asyncio
async def test_accumulate_fill_data_entry_filled_stop_active():
    from app.orb_monitor import _accumulate_fill_data

    entry_state = _make_order_state("filled", 10, "738.00")
    stop_state = _make_order_state("new", 0)   # active stop

    mock_executor = AsyncMock()
    mock_executor.get_order_state = AsyncMock(side_effect=[entry_state, stop_state])

    cmd_rows = [
        _make_cmd("entry-id", "ENTRY"),
        _make_cmd("stop-id", "STOP"),
    ]
    pos_row = {"broker_order_id": "entry-broker", "stop_order_id": "stop-broker"}

    (buy_qty, buy_cost, sell_qty, sell_proceeds,
     all_terminal, has_stop, stop_bid) = await _accumulate_fill_data(cmd_rows, pos_row, mock_executor)

    assert buy_qty == 10
    assert buy_cost == Decimal("7380.00")
    assert sell_qty == 0
    assert all_terminal is True        # entry is filled = terminal
    assert has_stop is True            # stop is active (new)


@pytest.mark.asyncio
async def test_accumulate_fill_data_all_closed():
    from app.orb_monitor import _accumulate_fill_data

    entry_state = _make_order_state("filled", 10, "738.00")
    stop_state = _make_order_state("filled", 10, "733.00")   # stop hit

    mock_executor = AsyncMock()
    mock_executor.get_order_state = AsyncMock(side_effect=[entry_state, stop_state])

    cmd_rows = [_make_cmd("entry-id", "ENTRY"), _make_cmd("stop-id", "STOP")]
    pos_row = {"broker_order_id": "eb", "stop_order_id": "sb"}

    (buy_qty, buy_cost, sell_qty, sell_proceeds,
     all_terminal, has_stop, stop_bid) = await _accumulate_fill_data(cmd_rows, pos_row, mock_executor)

    assert buy_qty == 10
    assert sell_qty == 10
    assert sell_proceeds == Decimal("7330.00")
    assert all_terminal is True
    assert has_stop is False   # stop filled = terminal, not active


@pytest.mark.asyncio
async def test_accumulate_fill_data_entry_not_filled():
    from app.orb_monitor import _accumulate_fill_data

    entry_state = _make_order_state("new", 0)   # not filled yet

    mock_executor = AsyncMock()
    mock_executor.get_order_state = AsyncMock(return_value=entry_state)

    cmd_rows = [_make_cmd("entry-id", "ENTRY")]
    pos_row = {"broker_order_id": "eb", "stop_order_id": None}

    (buy_qty, buy_cost, sell_qty, sell_proceeds,
     all_terminal, has_stop, stop_bid) = await _accumulate_fill_data(cmd_rows, pos_row, mock_executor)

    assert buy_qty == 0
    assert all_terminal is False   # entry not terminal yet


@pytest.mark.asyncio
async def test_accumulate_fill_data_order_not_found_fails_open():
    from app.orb_monitor import _accumulate_fill_data

    mock_executor = AsyncMock()
    mock_executor.get_order_state = AsyncMock(return_value=None)
    mock_executor.get_order_state_by_broker_id = AsyncMock(return_value=None)

    cmd_rows = [_make_cmd("entry-id", "ENTRY", "broker-123")]
    pos_row = {"broker_order_id": "broker-123", "stop_order_id": None}

    (buy_qty, _, sell_qty, _,
     all_terminal, has_stop, _) = await _accumulate_fill_data(cmd_rows, pos_row, mock_executor)

    assert buy_qty == 0
    assert all_terminal is False   # unknown order = not terminal


# ---------------------------------------------------------------------------
# _configure_worker_logging — basic smoke test
# ---------------------------------------------------------------------------


def test_configure_worker_logging_runs_without_error():
    from app.orb_worker import _configure_worker_logging
    # Should not raise
    _configure_worker_logging()
    import logging
    assert logging.getLogger("httpx").level == logging.WARNING


# ---------------------------------------------------------------------------
# _verify_alpaca_at_startup — async, mocked probe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_alpaca_success_on_first_attempt():
    from app.orb_worker import _verify_alpaca_at_startup
    mock_probe = AsyncMock()
    mock_acct = MagicMock()
    mock_acct.account_number = "PA123"
    mock_acct.equity = Decimal("99000")
    mock_acct.buying_power = Decimal("350000")
    mock_probe.get_account = AsyncMock(return_value=mock_acct)
    result = await _verify_alpaca_at_startup(mock_probe)
    assert result is True
    assert mock_probe.get_account.call_count == 1


@pytest.mark.asyncio
async def test_verify_alpaca_401_returns_false():
    import httpx
    from app.orb_worker import _verify_alpaca_at_startup

    mock_probe = AsyncMock()
    exc = httpx.HTTPStatusError("401", request=MagicMock(), response=MagicMock())
    exc.response.status_code = 401
    mock_probe.get_account = AsyncMock(side_effect=exc)

    result = await _verify_alpaca_at_startup(mock_probe)
    assert result is False
    assert mock_probe.get_account.call_count == 1  # hard exit on 401


@pytest.mark.asyncio
async def test_verify_alpaca_transient_then_success():
    import httpx
    from app.orb_worker import _verify_alpaca_at_startup

    mock_probe = AsyncMock()
    mock_acct = MagicMock()
    mock_acct.account_number = "PA123"
    mock_acct.equity = Decimal("99000")
    mock_acct.buying_power = Decimal("350000")

    exc = httpx.HTTPStatusError("503", request=MagicMock(), response=MagicMock())
    exc.response.status_code = 503

    mock_probe.get_account = AsyncMock(side_effect=[exc, exc, mock_acct])

    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await _verify_alpaca_at_startup(mock_probe)
    assert result is True
    assert mock_probe.get_account.call_count == 3


@pytest.mark.asyncio
async def test_verify_alpaca_all_attempts_fail():
    from app.orb_worker import _verify_alpaca_at_startup

    mock_probe = AsyncMock()
    mock_probe.get_account = AsyncMock(side_effect=ConnectionError("timeout"))

    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await _verify_alpaca_at_startup(mock_probe)
    assert result is False
    assert mock_probe.get_account.call_count == 5


# ---------------------------------------------------------------------------
# _add_etf_floor_to_universe — ETF floor addition
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_add_etf_floor_adds_missing_etfs():
    from app.orb_scan import _add_etf_floor_to_universe

    universe: list[dict] = [{"symbol": "AAPL", "atr14": Decimal("5")}]
    bars = [{"h": "500", "l": "495", "c": "498", "v": "50000000"}] * 20
    mock_executor = AsyncMock()
    mock_executor.get_bars = AsyncMock(return_value={"SPY": bars, "QQQ": bars})

    await _add_etf_floor_to_universe(universe, date(2026, 12, 4), mock_executor, "iex")

    syms = {u["symbol"] for u in universe}
    assert "SPY" in syms
    assert "QQQ" in syms
    assert all(u.get("is_etf_floor") for u in universe if u["symbol"] in ("SPY", "QQQ"))
    kw = mock_executor.get_bars.call_args.kwargs
    assert kw["feed"] == "sip" and kw["adjustment"] == "split" and kw["timeframe"] == "1Day"


@pytest.mark.asyncio
async def test_add_etf_floor_skips_etf_without_bars():
    """No hard-coded fallback prices: an ETF without daily bars is not added."""
    from app.orb_scan import _add_etf_floor_to_universe

    universe: list[dict] = [{"symbol": "AAPL", "atr14": Decimal("5")}]
    mock_executor = AsyncMock()
    mock_executor.get_bars = AsyncMock(return_value={})

    await _add_etf_floor_to_universe(universe, date(2026, 12, 4), mock_executor, "iex")

    assert [u["symbol"] for u in universe] == ["AAPL"]


@pytest.mark.asyncio
async def test_add_etf_floor_skips_already_present():
    from app.orb_scan import _add_etf_floor_to_universe

    universe: list[dict] = [
        {"symbol": "SPY", "is_etf_floor": True, "atr14": Decimal("7")},
        {"symbol": "QQQ", "is_etf_floor": True, "atr14": Decimal("8")},
    ]
    mock_executor = AsyncMock()
    mock_executor.get_bars = AsyncMock(return_value={})

    await _add_etf_floor_to_universe(universe, date(2026, 12, 4), mock_executor, "iex")

    # Should not duplicate
    spy_count = sum(1 for u in universe if u["symbol"] == "SPY")
    qqq_count = sum(1 for u in universe if u["symbol"] == "QQQ")
    assert spy_count == 1
    assert qqq_count == 1


@pytest.mark.asyncio
async def test_add_etf_floor_uses_real_atr_when_bars_available():
    from app.orb_scan import _add_etf_floor_to_universe

    universe: list[dict] = []
    # Provide enough fake bars for atr14 (needs >= 15)
    fake_bars = [{"h": "740", "l": "735", "c": "738", "v": "80000000"}] * 20

    mock_executor = AsyncMock()
    mock_executor.get_bars = AsyncMock(return_value={"SPY": fake_bars, "QQQ": fake_bars})

    await _add_etf_floor_to_universe(universe, date(2026, 12, 4), mock_executor, "iex")

    spy = next(u for u in universe if u["symbol"] == "SPY")
    # With all bars identical (high=740, low=735), ATR14 = 5 (H-L)
    assert spy["atr14"] is not None
    assert spy["atr14"] > 0
    assert spy["prior_close"] == Decimal("738")
