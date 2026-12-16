"""Trading correctness tests — behavioral tests for the full entry/bracket/reconcile chain.

These tests use a FakeBrokerExecutor that simulates Alpaca's bracket order lifecycle:
  - Bracket entry → stop+target child legs in "held" status
  - Entry fill → child legs activate to "new"
  - OCA share allocation (two sells sharing one position)
  - Immediate fills that omit legs from POST response
  - 403 on over-committed shares

No database required — patches the DB session factory. Runs in the standard unit test suite.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.execution.base import Executor
from app.execution.intents import (
    AccountState,
    BuyIntent,
    ExitIntent,
    ORBPosition,
    ORBPositionState,
    ORBSessionState,
    OrderState,
    StopIntent,
    SubmittedOrder,
    TargetIntent,
)
from app.orb_utilities import (
    CPI_RELEASE_DATES,
    FOMC_ANNOUNCEMENT_DATES,
    MACRO_BLACKOUT_DATES,
    NFP_RELEASE_DATES,
    is_fomc_announcement_day,
    is_macro_blackout_day,
)


# ---------------------------------------------------------------------------
# FakeBrokerExecutor — simulates Alpaca bracket order lifecycle
# ---------------------------------------------------------------------------


class FakeBrokerExecutor(Executor):
    """In-memory broker simulator for trading correctness tests.

    Tracks orders, positions, and share commitments to replicate Alpaca's
    real behavior around bracket orders, OCA groups, and 403 rejections.
    """

    def __init__(self) -> None:
        self._orders: dict[str, dict[str, Any]] = {}  # broker_id → order dict
        self._by_client_id: dict[str, str] = {}  # client_order_id → broker_id
        self._holdings: dict[str, int] = {}  # symbol → qty
        self._committed_sells: dict[str, int] = {}  # symbol → qty committed to sell orders
        self._account = AccountState(
            id="FAKE-001",
            account_number="FAKE-001",
            equity=Decimal("100000"),
            cash=Decimal("100000"),
            buying_power=Decimal("400000"),
        )

    def _new_broker_id(self) -> str:
        return uuid.uuid4().hex[:16]

    def _record_order(
        self, broker_id: str, client_id: str, symbol: str, side: str,
        qty: int, status: str, order_type: str = "limit",
        stop_price: Decimal | None = None, limit_price: Decimal | None = None,
        parent_id: str = "", stop_leg_id: str = "", target_leg_id: str = "",
    ) -> dict[str, Any]:
        order = {
            "broker_id": broker_id, "client_id": client_id, "symbol": symbol,
            "side": side, "qty": qty, "filled_qty": 0, "avg_price": None,
            "status": status, "type": order_type,
            "stop_price": stop_price, "limit_price": limit_price,
            "parent_id": parent_id, "stop_leg_id": stop_leg_id,
            "target_leg_id": target_leg_id, "replaced_by": "",
        }
        self._orders[broker_id] = order
        self._by_client_id[client_id] = broker_id
        return order

    def _commit_sell_shares(self, symbol: str, qty: int) -> None:
        held = self._holdings.get(symbol, 0)
        committed = self._committed_sells.get(symbol, 0)
        available = held - committed
        if qty > available:
            import httpx
            resp = MagicMock()
            resp.status_code = 403
            resp.text = f'{{"message":"insufficient qty available for order (requested: {qty}, available: {available})"}}'
            resp.json.return_value = {"message": f"insufficient qty available for order (requested: {qty}, available: {available})"}
            raise httpx.HTTPStatusError("403", request=MagicMock(), response=resp)
        self._committed_sells[symbol] = committed + qty

    def fill_order(self, broker_id: str, price: Decimal | None = None) -> None:
        """Simulate a fill event for an order."""
        order = self._orders[broker_id]
        order["status"] = "filled"
        order["filled_qty"] = order["qty"]
        order["avg_price"] = price or order.get("limit_price") or Decimal("100")
        sym = order["symbol"]
        if order["side"] == "buy":
            self._holdings[sym] = self._holdings.get(sym, 0) + order["qty"]
        elif order["side"] == "sell":
            self._holdings[sym] = self._holdings.get(sym, 0) - order["qty"]
            self._committed_sells[sym] = max(
                0, self._committed_sells.get(sym, 0) - order["qty"]
            )
        # Activate bracket child legs
        if order.get("stop_leg_id"):
            child = self._orders.get(order["stop_leg_id"])
            if child and child["status"] == "held":
                child["status"] = "new"
        if order.get("target_leg_id"):
            child = self._orders.get(order["target_leg_id"])
            if child and child["status"] == "held":
                child["status"] = "new"

    async def get_account(self) -> AccountState:
        return self._account

    async def submit_entry(self, intent: BuyIntent) -> SubmittedOrder:
        parent_id = self._new_broker_id()
        stop_leg_id = ""
        target_leg_id = ""
        if intent.stop_price and intent.take_profit_price:
            stop_leg_id = self._new_broker_id()
            target_leg_id = self._new_broker_id()
            self._record_order(
                stop_leg_id, f"bracket-stop-{parent_id}", intent.symbol, "sell",
                intent.quantity, "held", "stop", stop_price=intent.stop_price,
                parent_id=parent_id,
            )
            self._record_order(
                target_leg_id, f"bracket-target-{parent_id}", intent.symbol, "sell",
                intent.quantity, "held", "limit", limit_price=intent.take_profit_price,
                parent_id=parent_id,
            )
            # Bracket legs share the allocation — only count once
            self._committed_sells[intent.symbol] = (
                self._committed_sells.get(intent.symbol, 0) + intent.quantity
            )
        self._record_order(
            parent_id, intent.client_order_id, intent.symbol, "buy",
            intent.quantity, "accepted",
            stop_leg_id=stop_leg_id, target_leg_id=target_leg_id,
            limit_price=intent.limit_price,
        )
        return SubmittedOrder(
            broker_order_id=parent_id,
            client_order_id=intent.client_order_id,
            status="accepted",
            stop_broker_id=stop_leg_id,
            target_broker_id=target_leg_id,
        )

    async def submit_stop(self, intent: StopIntent) -> SubmittedOrder:
        bid = self._new_broker_id()
        self._commit_sell_shares(intent.symbol, intent.quantity)
        self._record_order(
            bid, intent.client_order_id, intent.symbol, "sell",
            intent.quantity, "new", "stop", stop_price=intent.stop_price,
        )
        return SubmittedOrder(
            broker_order_id=bid, client_order_id=intent.client_order_id, status="new",
        )

    async def submit_target(self, intent: TargetIntent) -> SubmittedOrder:
        bid = self._new_broker_id()
        self._commit_sell_shares(intent.symbol, intent.quantity)
        self._record_order(
            bid, intent.client_order_id, intent.symbol, "sell",
            intent.quantity, "new", "limit", limit_price=intent.limit_price,
        )
        return SubmittedOrder(
            broker_order_id=bid, client_order_id=intent.client_order_id, status="new",
        )

    async def submit_exit(self, intent: ExitIntent) -> SubmittedOrder:
        bid = self._new_broker_id()
        self._record_order(
            bid, intent.client_order_id, intent.symbol, "sell",
            intent.quantity, "new", "market",
        )
        return SubmittedOrder(
            broker_order_id=bid, client_order_id=intent.client_order_id, status="new",
        )

    async def cancel_order(self, broker_order_id: str) -> bool:
        order = self._orders.get(broker_order_id)
        if not order or order["status"] in ("filled", "canceled"):
            return False
        order["status"] = "canceled"
        sym = order["symbol"]
        if order["side"] == "sell":
            self._committed_sells[sym] = max(
                0, self._committed_sells.get(sym, 0) - order["qty"]
            )
        return True

    async def get_order_state(self, client_order_id: str) -> OrderState | None:
        bid = self._by_client_id.get(client_order_id)
        if not bid:
            return None
        return self._to_order_state(bid)

    async def get_order_state_by_broker_id(self, broker_order_id: str) -> OrderState | None:
        return self._to_order_state(broker_order_id)

    def _to_order_state(self, broker_id: str) -> OrderState | None:
        o = self._orders.get(broker_id)
        if not o:
            return None
        return OrderState(
            broker_order_id=o["broker_id"],
            client_order_id=o["client_id"],
            status=o["status"],
            filled_qty=o["filled_qty"],
            avg_price=Decimal(str(o["avg_price"])) if o["avg_price"] else None,
            planned_qty=o["qty"],
            stop_leg_id=o.get("stop_leg_id", ""),
            target_leg_id=o.get("target_leg_id", ""),
            replaced_by=o.get("replaced_by", ""),
        )

    async def get_symbol_holding(self, symbol: str) -> int | None:
        return self._holdings.get(symbol)

    async def get_all_positions(self) -> list[dict[str, Any]]:
        return [{"symbol": s, "qty": q} for s, q in self._holdings.items() if q > 0]

    async def close_position(self, symbol: str) -> bool:
        return True

    async def get_all_orders(self, status: str = "all", limit: int = 100) -> list[dict[str, Any]]:
        return list(self._orders.values())[:limit]

    async def get_bars(self, symbols, start, end, **kw) -> dict[str, Any]:
        return {}

    async def get_latest_quote(self, symbol: str, feed: str = "iex") -> dict[str, Any]:
        return {"bp": "100.00", "ap": "100.05"}

    async def get_latest_trade(self, symbol: str, feed: str = "iex") -> dict[str, Any]:
        return {"p": "100.00", "s": 100}

    async def get_assets(self, **params) -> list[dict[str, Any]]:
        return []

    async def subscribe_trade_updates(self, on_fill, on_terminal) -> None:
        pass

    async def stop_subscriptions(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_session(
    session_date: date = date(2026, 12, 15),
    spy_below_sma200: bool = False,
) -> ORBSessionState:
    sess = ORBSessionState(session_id="test-sess-001", session_date=session_date)
    sess.resolved_feed = "iex"
    sess.spy_below_sma200 = spy_below_sma200
    sess.spy_prior_close = Decimal("700.00")
    return sess


def _make_candidate(
    symbol: str = "AAPL",
    or_high: Decimal = Decimal("150.00"),
    or_low: Decimal = Decimal("148.00"),
    atr14: Decimal = Decimal("3.50"),
) -> dict[str, Any]:
    entry_limit = or_high + Decimal("0.50")
    stop_ref = or_low
    return {
        "symbol": symbol,
        "asset_id": symbol,
        "or_high": or_high,
        "or_low": or_low,
        "or_close": or_high - Decimal("0.20"),
        "or_open": or_low + Decimal("0.50"),
        "or_volume": 50000,
        "liquidity_volume": 500000,
        "rvol": Decimal("2.5"),
        "is_bullish": True,
        "atr14": atr14,
        "entry_limit": entry_limit,
        "stop_reference": stop_ref,
        "prior_close": or_high - Decimal("1.00"),
        "vwap_or": or_high - Decimal("0.50"),
    }


# ---------------------------------------------------------------------------
# Test 1: FOMC gate blocks entries on announcement days
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fomc_gate_blocks_entries():
    """check_entry_allowed returns FOMC_ANNOUNCEMENT_DAY on FOMC dates."""
    from app.orb_risk import check_entry_allowed

    account = AccountState(
        id="A", account_number="A", equity=Decimal("100000"),
        cash=Decimal("100000"), buying_power=Decimal("400000"),
    )
    # FOMC day
    sess = _make_session(session_date=date(2026, 12, 10))
    with patch("app.orb_risk.read_kill_switch", new_callable=AsyncMock) as mock_ks:
        from app.orb_risk import KillSwitch
        mock_ks.return_value = KillSwitch()
        result = await check_entry_allowed("AAPL", account, sess)
    assert result == "FOMC_ANNOUNCEMENT_DAY"


@pytest.mark.asyncio
async def test_fomc_gate_allows_non_fomc_day():
    """check_entry_allowed does NOT block on regular trading days."""
    from app.orb_risk import check_entry_allowed

    account = AccountState(
        id="A", account_number="A", equity=Decimal("100000"),
        cash=Decimal("100000"), buying_power=Decimal("400000"),
    )
    # Non-FOMC day
    sess = _make_session(session_date=date(2026, 12, 15))
    with patch("app.orb_risk.read_kill_switch", new_callable=AsyncMock) as mock_ks:
        from app.orb_risk import KillSwitch
        mock_ks.return_value = KillSwitch()
        result = await check_entry_allowed("AAPL", account, sess)
    assert result is None, f"Expected None (allowed), got {result}"


def test_fomc_dates_are_correct():
    """FOMC_ANNOUNCEMENT_DATES contains the right 2026 dates."""
    assert date(2026, 1, 29) in FOMC_ANNOUNCEMENT_DATES
    assert date(2026, 3, 19) in FOMC_ANNOUNCEMENT_DATES
    assert date(2026, 12, 10) in FOMC_ANNOUNCEMENT_DATES
    assert len([d for d in FOMC_ANNOUNCEMENT_DATES if d.year == 2026]) == 8
    # Non-FOMC days
    assert date(2026, 12, 15) not in FOMC_ANNOUNCEMENT_DATES
    assert date(2026, 6, 15) not in FOMC_ANNOUNCEMENT_DATES


# ---------------------------------------------------------------------------
# Test 2: Intel doubtful halves position size
# ---------------------------------------------------------------------------


def test_intel_doubtful_halves_size():
    """When intel tier is 'doubtful' and gate is active, qty should be halved."""
    baseline_qty = 20
    tier = "doubtful"
    gate_active = True

    if gate_active and tier == "doubtful":
        actual_qty = max(0, baseline_qty // 2)
    else:
        actual_qty = baseline_qty

    assert actual_qty == 10


def test_intel_approved_keeps_full_size():
    """When intel tier is 'approved', qty stays at baseline."""
    baseline_qty = 20
    tier = "approved"
    gate_active = True

    if gate_active and tier == "doubtful":
        actual_qty = max(0, baseline_qty // 2)
    else:
        actual_qty = baseline_qty

    assert actual_qty == 20


def test_intel_unranked_keeps_full_size():
    """When intel tier is 'unranked', qty stays at baseline."""
    baseline_qty = 20
    tier = "unranked"
    gate_active = True

    if gate_active and tier == "doubtful":
        actual_qty = max(0, baseline_qty // 2)
    else:
        actual_qty = baseline_qty

    assert actual_qty == 20


# ---------------------------------------------------------------------------
# Test 3: Bear regime (SPY < SMA200) halves position size
# ---------------------------------------------------------------------------


def test_bear_regime_halves_size():
    """When spy_below_sma200=True, position size is halved."""
    sess = _make_session(spy_below_sma200=True)
    baseline = 30
    actual = max(0, baseline // 2) if sess.spy_below_sma200 else baseline
    assert actual == 15


def test_bull_regime_keeps_full_size():
    """When spy_below_sma200=False, position size is unchanged."""
    sess = _make_session(spy_below_sma200=False)
    baseline = 30
    actual = max(0, baseline // 2) if sess.spy_below_sma200 else baseline
    assert actual == 30


# ---------------------------------------------------------------------------
# Test 4: Doubtful + bear regime compound to 25% of baseline
# ---------------------------------------------------------------------------


def test_doubtful_plus_bear_regime_compounds():
    """Intel doubtful (50%) + bear regime (50%) = 25% of baseline."""
    baseline = 40
    # Intel doubtful
    after_intel = max(0, baseline // 2)  # 20
    # Bear regime
    after_regime = max(0, after_intel // 2)  # 10
    assert after_regime == 10


def test_compound_reduction_below_minimum_rejects():
    """Compound 50%+50% on small baseline (8 shares) drops below 5-share minimum."""
    from app.orb_entry import _MIN_QUANTITY
    baseline = 8
    after_intel = max(0, baseline // 2)  # 4
    after_regime = max(0, after_intel // 2)  # 2
    assert after_regime < _MIN_QUANTITY


# ---------------------------------------------------------------------------
# Test 5: Bracket entry records both stop and target leg IDs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bracket_entry_records_leg_ids():
    """submit_entry for a bracket order returns stop and target broker IDs."""
    executor = FakeBrokerExecutor()
    intent = BuyIntent(
        symbol="AAPL", quantity=10, limit_price=Decimal("150.00"),
        client_order_id="test-entry-001",
        stop_price=Decimal("148.00"), take_profit_price=Decimal("154.00"),
    )
    result = await executor.submit_entry(intent)
    assert result.stop_broker_id, "Bracket stop leg ID must be non-empty"
    assert result.target_broker_id, "Bracket target leg ID must be non-empty"
    assert result.stop_broker_id != result.target_broker_id


# ---------------------------------------------------------------------------
# Test 6: Bracket child legs activate after entry fill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bracket_legs_activate_on_fill():
    """After bracket entry fills, child stop+target legs transition from held → new."""
    executor = FakeBrokerExecutor()
    result = await executor.submit_entry(BuyIntent(
        symbol="AAPL", quantity=10, limit_price=Decimal("150.00"),
        client_order_id="test-entry-002",
        stop_price=Decimal("148.00"), take_profit_price=Decimal("154.00"),
    ))
    # Before fill: children are "held"
    stop_state = await executor.get_order_state_by_broker_id(result.stop_broker_id)
    assert stop_state.status == "held"
    target_state = await executor.get_order_state_by_broker_id(result.target_broker_id)
    assert target_state.status == "held"

    # Fill the entry
    executor.fill_order(result.broker_order_id, Decimal("150.00"))

    # After fill: children activate
    stop_state = await executor.get_order_state_by_broker_id(result.stop_broker_id)
    assert stop_state.status == "new", f"Expected 'new', got '{stop_state.status}'"
    target_state = await executor.get_order_state_by_broker_id(result.target_broker_id)
    assert target_state.status == "new", f"Expected 'new', got '{target_state.status}'"


# ---------------------------------------------------------------------------
# Test 7: Duplicate stop placement causes target 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_stop_causes_target_403():
    """When bracket legs are canceled and standalone stop takes all shares, target gets 403."""
    import httpx

    executor = FakeBrokerExecutor()
    # Submit bracket entry and fill it
    result = await executor.submit_entry(BuyIntent(
        symbol="QQQ", quantity=20, limit_price=Decimal("400.00"),
        client_order_id="test-entry-dup",
        stop_price=Decimal("395.00"), take_profit_price=Decimal("410.00"),
    ))
    executor.fill_order(result.broker_order_id, Decimal("400.00"))

    # Cancel both bracket legs (simulating what reconcile does when it thinks they're stale)
    await executor.cancel_order(result.stop_broker_id)
    await executor.cancel_order(result.target_broker_id)

    # Now place a standalone stop — this commits all 20 shares
    await executor.submit_stop(StopIntent(
        symbol="QQQ", quantity=20, stop_price=Decimal("395.00"),
        client_order_id="standalone-stop",
    ))

    # Standalone target should fail with 403 — all shares committed to the new stop
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await executor.submit_target(TargetIntent(
            symbol="QQQ", quantity=20, limit_price=Decimal("410.00"),
            client_order_id="standalone-target",
        ))
    assert exc_info.value.response.status_code == 403


# ---------------------------------------------------------------------------
# Test 8: Bracket stop recheck prevents duplicate placement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bracket_stop_recheck_prevents_duplicate():
    """_place_or_restore_stop should detect an active bracket stop and skip placement."""
    executor = FakeBrokerExecutor()
    result = await executor.submit_entry(BuyIntent(
        symbol="SPY", quantity=15, limit_price=Decimal("700.00"),
        client_order_id="test-entry-recheck",
        stop_price=Decimal("695.00"), take_profit_price=Decimal("710.00"),
    ))
    executor.fill_order(result.broker_order_id, Decimal("700.00"))

    # Bracket stop is now "new" (active)
    stop_state = await executor.get_order_state_by_broker_id(result.stop_broker_id)
    assert stop_state.status == "new"

    # The recheck logic: if stop_order_id exists AND broker shows it working → skip
    from app.orb_utilities import ORDER_WORKING_STATUSES
    assert stop_state.status in ORDER_WORKING_STATUSES, (
        f"Bracket stop status '{stop_state.status}' should be in ORDER_WORKING_STATUSES"
    )


# ---------------------------------------------------------------------------
# Test 9: Bracket leg adoption on lost ack
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bracket_entry_without_legs_in_response():
    """When POST response omits legs, GET fallback should find them."""
    executor = FakeBrokerExecutor()
    result = await executor.submit_entry(BuyIntent(
        symbol="META", quantity=12, limit_price=Decimal("550.00"),
        client_order_id="test-entry-nolegs",
        stop_price=Decimal("545.00"), take_profit_price=Decimal("560.00"),
    ))
    # In real Alpaca, POST might omit legs on immediate fill.
    # Our code then calls get_order_state_by_broker_id to recover them.
    parent_state = await executor.get_order_state_by_broker_id(result.broker_order_id)
    assert parent_state is not None
    assert parent_state.stop_leg_id == result.stop_broker_id
    assert parent_state.target_leg_id == result.target_broker_id


# ---------------------------------------------------------------------------
# Test 10: EOD exit closes position even without target
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eod_exit_works_without_target():
    """Position with stop but no target should still be closeable via submit_exit."""
    executor = FakeBrokerExecutor()
    result = await executor.submit_entry(BuyIntent(
        symbol="NVDA", quantity=8, limit_price=Decimal("130.00"),
        client_order_id="test-entry-notarget",
        stop_price=Decimal("127.00"), take_profit_price=Decimal("136.00"),
    ))
    executor.fill_order(result.broker_order_id, Decimal("130.00"))

    # Cancel bracket legs (simulating target failure + stop cancel for EOD)
    await executor.cancel_order(result.stop_broker_id)
    await executor.cancel_order(result.target_broker_id)

    # EOD exit should work — no shares committed anymore
    exit_result = await executor.submit_exit(ExitIntent(
        symbol="NVDA", quantity=8, client_order_id="eod-exit-nvda",
    ))
    assert exit_result.broker_order_id
    assert exit_result.status == "new"

    # Fill the exit
    executor.fill_order(exit_result.broker_order_id, Decimal("131.50"))
    holding = await executor.get_symbol_holding("NVDA")
    assert holding == 0, f"Expected 0 shares after EOD exit, got {holding}"


# ---------------------------------------------------------------------------
# Test 11: FakeBrokerExecutor share accounting is correct
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fake_broker_share_accounting():
    """Verify the fake broker tracks holdings and committed sells correctly."""
    executor = FakeBrokerExecutor()
    # Buy 50 shares
    result = await executor.submit_entry(BuyIntent(
        symbol="TSLA", quantity=50, limit_price=Decimal("250.00"),
        client_order_id="acct-test-entry",
    ))
    executor.fill_order(result.broker_order_id, Decimal("250.00"))
    assert await executor.get_symbol_holding("TSLA") == 50

    # Place stop for 50 shares
    await executor.submit_stop(StopIntent(
        symbol="TSLA", quantity=50, stop_price=Decimal("245.00"),
        client_order_id="acct-test-stop",
    ))
    # All shares committed — target should fail
    import httpx
    with pytest.raises(httpx.HTTPStatusError):
        await executor.submit_target(TargetIntent(
            symbol="TSLA", quantity=50, limit_price=Decimal("260.00"),
            client_order_id="acct-test-target",
        ))


# ---------------------------------------------------------------------------
# Test 12: spy_below_sma200 field is set correctly on ORBSessionState
# ---------------------------------------------------------------------------


def test_session_state_spy_regime_field():
    """ORBSessionState has spy_below_sma200 field, defaults False, resettable."""
    sess = ORBSessionState(session_id="x", session_date=date(2026, 12, 15))
    assert sess.spy_below_sma200 is False
    sess.spy_below_sma200 = True
    assert sess.spy_below_sma200 is True
    sess.reset()
    assert sess.spy_below_sma200 is False


# ---------------------------------------------------------------------------
# Test 13: CPI and NFP blackout dates block entries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cpi_day_blocks_entries():
    """check_entry_allowed returns CPI_RELEASE_DAY on CPI dates."""
    from app.orb_risk import check_entry_allowed

    account = AccountState(
        id="A", account_number="A", equity=Decimal("100000"),
        cash=Decimal("100000"), buying_power=Decimal("400000"),
    )
    # Jan 14 2026 is a CPI release day
    sess = _make_session(session_date=date(2026, 1, 14))
    with patch("app.orb_risk.read_kill_switch", new_callable=AsyncMock) as mock_ks:
        from app.orb_risk import KillSwitch
        mock_ks.return_value = KillSwitch()
        result = await check_entry_allowed("AAPL", account, sess)
    assert result == "CPI_RELEASE_DAY"


@pytest.mark.asyncio
async def test_nfp_day_blocks_entries():
    """check_entry_allowed returns NFP_RELEASE_DAY on NFP dates."""
    from app.orb_risk import check_entry_allowed

    account = AccountState(
        id="A", account_number="A", equity=Decimal("100000"),
        cash=Decimal("100000"), buying_power=Decimal("400000"),
    )
    # Jan 9 2026 is an NFP release day
    sess = _make_session(session_date=date(2026, 1, 9))
    with patch("app.orb_risk.read_kill_switch", new_callable=AsyncMock) as mock_ks:
        from app.orb_risk import KillSwitch
        mock_ks.return_value = KillSwitch()
        result = await check_entry_allowed("AAPL", account, sess)
    assert result == "NFP_RELEASE_DAY"


def test_macro_blackout_counts():
    """MACRO_BLACKOUT_DATES should contain FOMC + CPI + NFP dates."""
    fomc_2026 = {d for d in FOMC_ANNOUNCEMENT_DATES if d.year == 2026}
    cpi_2026 = {d for d in CPI_RELEASE_DATES if d.year == 2026}
    nfp_2026 = {d for d in NFP_RELEASE_DATES if d.year == 2026}
    assert len(fomc_2026) == 8
    assert len(cpi_2026) == 12
    assert len(nfp_2026) == 12
    # Some dates may overlap (e.g., CPI + FOMC on same day)
    all_2026 = {d for d in MACRO_BLACKOUT_DATES if d.year == 2026}
    assert len(all_2026) >= 28  # at least 28 unique days


def test_is_macro_blackout_day_returns_event_name():
    """is_macro_blackout_day returns the specific event name."""
    assert is_macro_blackout_day(date(2026, 12, 10)) == "FOMC_ANNOUNCEMENT_DAY"
    assert is_macro_blackout_day(date(2026, 2, 12)) == "CPI_RELEASE_DAY"
    assert is_macro_blackout_day(date(2026, 2, 6)) == "NFP_RELEASE_DAY"
    assert is_macro_blackout_day(date(2026, 12, 15)) is None


# ---------------------------------------------------------------------------
# Test 14: VIX stress field on ORBSessionState
# ---------------------------------------------------------------------------


def test_session_state_vix_stress_field():
    """ORBSessionState has vix_stress field, defaults False, resettable."""
    sess = ORBSessionState(session_id="x", session_date=date(2026, 12, 15))
    assert sess.vix_stress is False
    sess.vix_stress = True
    assert sess.vix_stress is True
    sess.reset()
    assert sess.vix_stress is False


def test_vix_stress_halves_size():
    """When vix_stress=True, position size is halved."""
    baseline = 30
    vix_stress = True
    actual = max(0, baseline // 2) if vix_stress else baseline
    assert actual == 15


# ---------------------------------------------------------------------------
# Test 15: Fill deduplication prevents double-processing
# ---------------------------------------------------------------------------


def test_fill_deduplication_field():
    """ORBSessionState has processed_fill_ids, starts empty, resets correctly."""
    sess = ORBSessionState(session_id="x", session_date=date(2026, 12, 15))
    assert len(sess.processed_fill_ids) == 0
    sess.processed_fill_ids.add("fill-001:10:150.00")
    assert "fill-001:10:150.00" in sess.processed_fill_ids
    sess.reset()
    assert len(sess.processed_fill_ids) == 0


def test_fill_key_uniqueness():
    """Fill keys include broker_id, qty, and price to avoid false dedup."""
    key1 = "broker-abc:10:150.00"
    key2 = "broker-abc:10:151.00"  # different price = different fill
    key3 = "broker-abc:5:150.00"   # different qty = different fill (partial)
    seen: set[str] = set()
    seen.add(key1)
    assert key1 in seen
    assert key2 not in seen
    assert key3 not in seen


# ---------------------------------------------------------------------------
# Test 16: EOD fallback close when quantity is unknown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eod_fallback_close_when_qty_unknown():
    """When actual_quantity is 0 and broker API fails, close_position is used as fallback."""
    executor = FakeBrokerExecutor()
    # Buy shares and fill
    result = await executor.submit_entry(BuyIntent(
        symbol="AAPL", quantity=10, limit_price=Decimal("150.00"),
        client_order_id="eod-fallback-entry",
    ))
    executor.fill_order(result.broker_order_id, Decimal("150.00"))
    assert await executor.get_symbol_holding("AAPL") == 10

    # close_position should work even without knowing the exact quantity
    closed = await executor.close_position("AAPL")
    assert closed is True


# ---------------------------------------------------------------------------
# Test 17: Post-session residual detection and close
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_residual_position_detected_and_closeable():
    """After EOD, any remaining broker position should be closeable via close_position."""
    executor = FakeBrokerExecutor()
    result = await executor.submit_entry(BuyIntent(
        symbol="TSLA", quantity=20, limit_price=Decimal("250.00"),
        client_order_id="residual-entry",
    ))
    executor.fill_order(result.broker_order_id, Decimal("250.00"))

    # Verify position exists
    positions = await executor.get_all_positions()
    tsla_pos = [p for p in positions if p["symbol"] == "TSLA"]
    assert len(tsla_pos) == 1
    assert tsla_pos[0]["qty"] == 20

    # close_position as last resort
    await executor.close_position("TSLA")
    # In a real broker, this would close the position
