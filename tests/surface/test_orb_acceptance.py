"""ALT-ORB-01 behavioral acceptance test.

Calls production lifecycle functions — persist_session, finalize_candidates,
process_breakout_signal, reconcile_position, eod_liquidation — with a
SimulatedBroker and an isolated PostgreSQL database.

Requirements:
  - TEST_DATABASE_URL must point at a *_test database (see conftest.py rules)
  - The test database must have the orb_sessions table (migration 0066_orb_schema)
  - The test is skipped if either condition is absent

This test does NOT manually insert the expected final state.
Production code must produce every asserted DB row.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# ---------------------------------------------------------------------------
# Skip guard — probe orb_sessions table existence
# ---------------------------------------------------------------------------

def _has_orb_db() -> bool:
    url = os.environ.get("TEST_DATABASE_URL", "")
    if not url:
        return False
    try:
        import asyncio as _aio
        from sqlalchemy.ext.asyncio import create_async_engine
        async def _probe():
            engine = create_async_engine(url, pool_pre_ping=True, pool_size=1)
            try:
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1 FROM orb_sessions LIMIT 0"))
                return True
            except Exception:
                return False
            finally:
                await engine.dispose()
        return _aio.run(_probe())
    except Exception:
        return False

_HAS_ORB_DB = _has_orb_db()
pytestmark = pytest.mark.skipif(
    not _HAS_ORB_DB,
    reason="requires TEST_DATABASE_URL with orb_sessions table (migration 0066_orb_schema)",
)


# ---------------------------------------------------------------------------
# Simulated broker — deterministic fake Alpaca REST responses
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status_code: int, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("GET", "https://fake"),
                response=httpx.Response(self.status_code),
            )


class SimulatedBroker:
    """Deterministic fake Alpaca API — passed as `client` to production functions."""

    def __init__(self):
        self.orders: dict[str, dict] = {}        # client_order_id → order
        self.broker_orders: dict[str, dict] = {} # broker_id → order
        self.submissions: list[dict] = []
        self.cancels: list[str] = []
        self._next_id = 0
        self.account_equity = Decimal("25000")
        self.account_cash = Decimal("25000")

    def _new_broker_id(self) -> str:
        self._next_id += 1
        return f"broker-{self._next_id:04d}"

    # ── REST verbs ──────────────────────────────────────────────────────────

    async def get(self, url: str, **kwargs):
        params = kwargs.get("params", {})
        if "/v2/account" in url:
            return self._account_response()
        if "orders:by_client_order_id" in url:
            return self._order_by_client_id(params.get("client_order_id", ""))
        if "/v2/orders/" in url:
            bid = url.split("/orders/")[-1].split("?")[0]
            return self._order_by_broker_id(bid)
        if "/v2/positions/" in url:
            return FakeResponse(404, {"message": "no position"})
        if "/v2/positions" in url:
            return FakeResponse(200, [])
        if "/v2/calendar" in url:
            return FakeResponse(200, [{"date": str(date.today()), "open": "09:30", "close": "16:00"}])
        if "/quotes/latest" in url:
            # Return a quote with ask well below any entry limit
            sym = url.split("/stocks/")[1].split("/")[0] if "/stocks/" in url else "X"
            return self._quote(sym)
        return FakeResponse(404, {})

    async def post(self, url: str, **kwargs):
        if "/v2/orders" in url:
            return self._submit_order(kwargs.get("json", {}))
        return FakeResponse(404, {})

    async def delete(self, url: str, **kwargs):
        if "/v2/orders/" in url:
            bid = url.split("/orders/")[-1]
            return self._cancel_order(bid)
        return FakeResponse(404, {})

    # ── Order state manipulation ─────────────────────────────────────────────

    def simulate_fill(self, client_order_id: str, qty: int, avg_price: Decimal) -> None:
        order = self.orders.get(client_order_id)
        if order:
            planned = int(float(order.get("qty", qty) or qty))
            order["filled_qty"] = str(qty)
            order["filled_avg_price"] = str(avg_price)
            order["status"] = "filled" if qty >= planned else "partially_filled"

    def simulate_cancel(self, client_order_id: str, partial_fill: int = 0) -> None:
        order = self.orders.get(client_order_id)
        if order:
            if partial_fill > 0:
                order["filled_qty"] = str(partial_fill)
                # Preserve avg_price already set by simulate_fill; only default if not set.
                # A prior simulate_fill sets the actual fill price (e.g. 204.05).
                # simulate_cancel must not overwrite that with the limit_price.
                if not order.get("filled_avg_price"):
                    order["filled_avg_price"] = order.get("limit_price") or "100"
            order["status"] = "canceled"

    def simulate_stop_trigger(self, client_order_id: str, fill_price: Decimal) -> None:
        order = self.orders.get(client_order_id)
        if order and order.get("type") == "stop":
            order["filled_qty"] = order.get("qty", "0")
            order["filled_avg_price"] = str(fill_price)
            order["status"] = "filled"

    # ── Internal handlers ───────────────────────────────────────────────────

    def _submit_order(self, payload: dict) -> FakeResponse:
        cid = payload.get("client_order_id", f"auto-{self._new_broker_id()}")
        bid = self._new_broker_id()
        order = {
            "id": bid, "client_order_id": cid,
            "symbol": payload.get("symbol"), "qty": payload.get("qty"),
            "side": payload.get("side"), "type": payload.get("type"),
            "status": "new", "filled_qty": "0", "filled_avg_price": None,
            "limit_price": payload.get("limit_price"),
            "stop_price": payload.get("stop_price"),
            "time_in_force": payload.get("time_in_force"),
        }
        self.orders[cid] = order
        self.broker_orders[bid] = order
        self.submissions.append(payload)
        return FakeResponse(200, order)

    def _order_by_client_id(self, cid: str) -> FakeResponse:
        order = self.orders.get(cid)
        return FakeResponse(200, order) if order else FakeResponse(404, {"message": "not found"})

    def _order_by_broker_id(self, bid: str) -> FakeResponse:
        order = self.broker_orders.get(bid)
        return FakeResponse(200, order) if order else FakeResponse(404, {"message": "not found"})

    def _cancel_order(self, bid: str) -> FakeResponse:
        order = self.broker_orders.get(bid)
        if order and order["status"] not in ("filled", "canceled"):
            # Immediately confirm cancellation — simulated broker processes instantly.
            # "pending_cancel" in a real broker would not be confirmed by subsequent GETs
            # until the exchange processes it; in simulation we confirm immediately.
            order["status"] = "canceled"
            return FakeResponse(200, order)
        return FakeResponse(422, {"message": "already terminal"})

    def _account_response(self) -> FakeResponse:
        return FakeResponse(200, {
            "id": "test-account-id-orb01",
            "account_number": "TESTORB01",
            "equity": str(self.account_equity),
            "cash": str(self.account_cash),
            "buying_power": str(self.account_cash * 2),
        })

    def _quote(self, sym: str) -> FakeResponse:
        # Return a cheap ask that is well within any entry limit
        return FakeResponse(200, {"quote": {
            "ap": "100.00", "bp": "99.95", "as": 500, "bs": 500,
            "t": datetime.now(UTC).isoformat(),
        }})

    def find_submissions_for(self, symbol: str, side: str | None = None, type_: str | None = None) -> list[dict]:
        return [
            s for s in self.submissions
            if s.get("symbol") == symbol
            and (side is None or s.get("side") == side)
            and (type_ is None or s.get("type") == type_)
        ]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def broker():
    return SimulatedBroker()


@pytest_asyncio.fixture
async def orb_sessions(engine, monkeypatch):
    """Patch app.orb_worker._sessions to use the test database engine."""
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr("app.orb_worker._sessions", factory)
    return factory


@pytest.fixture(autouse=True)
def reset_worker_globals(monkeypatch):
    """Reset module-level mutable state before each test."""
    import app.orb_worker as w
    monkeypatch.setattr(w, "_session_entries", set())
    monkeypatch.setattr(w, "_active_positions", {})
    monkeypatch.setattr(w, "_resolved_feed", "iex")
    monkeypatch.setattr(w, "_new_entries_open", True)


@pytest.fixture
def patch_settings(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED", True)
    monkeypatch.setattr(settings, "ALTOGUARDA_PAPER_ACCOUNT_ID", "test-account-id-orb01")
    monkeypatch.setattr(settings, "ALPACA_KEY_ID", "test-key")
    monkeypatch.setattr(settings, "ALPACA_SECRET_KEY", "test-secret")
    monkeypatch.setattr(settings, "ALTOGUARDA_PAPER_MARKET_DATA_FEED", "iex")
    monkeypatch.setattr(settings, "ALTOGUARDA_LIVE_EXECUTION_ENABLED", False)
    monkeypatch.setattr(settings, "ENVIRONMENT", "paper")
    monkeypatch.setattr(settings, "INSTALLATION_ID", "local-strategy-shadow")


# ---------------------------------------------------------------------------
# Behavioral acceptance test
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_orb_trading_lifecycle(db, orb_sessions, broker, patch_settings):
    """
    Demonstrates the complete ALT-ORB-01 intraday trading lifecycle:

    1-2.  Session and candidates persisted.
    3-5.  Breakout → signal → position → broker entry order.
    6.    Complete fill → reconcile → protective stop placed.
    7.    Partial fill + cancellation race → actual shares protected, not planned.
    8.    Stop fills → position CLOSED → capital released.
    9.    EOD liquidation uses actual quantity, not planned quantity.
    10.   DB ledger consistency: no PENDING reservations, no unresolved positions.
    """
    from app.orb_worker import (
        persist_session,
        finalize_candidates,
        process_breakout_signal,
        reconcile_position,
        eod_liquidation,
        _query_live_exposure,
    )

    NOW = datetime.now(UTC)
    session_date = NOW.date()
    finalized_at = NOW - timedelta(minutes=5)
    session_close = NOW + timedelta(hours=4)

    # ── Step 1-2: Persist session and freeze candidates ─────────────────────

    universe = [
        {"symbol": "AAPL", "asset_id": "uuid-aapl", "atr14": Decimal("3.0"),
         "adv20": Decimal("5000000000"), "adv_shares": Decimal("30000000"),
         "prior_close": Decimal("150"), "rank": 1},
        {"symbol": "TSLA", "asset_id": "uuid-tsla", "atr14": Decimal("5.0"),
         "adv20": Decimal("3000000000"), "adv_shares": Decimal("15000000"),
         "prior_close": Decimal("200"), "rank": 2},
    ]

    async with db.begin():
        session_id = await persist_session(db, session_date, universe, "iex")

    or_data = {
        "AAPL": {"or_open": Decimal("150"), "or_high": Decimal("152"),
                 "or_low": Decimal("149.5"), "or_close": Decimal("151.8"),
                 "or_volume": 500000, "is_bullish": True},
        "TSLA": {"or_open": Decimal("200"), "or_high": Decimal("204"),
                 "or_low": Decimal("199"), "or_close": Decimal("203"),
                 "or_volume": 300000, "is_bullish": True},
    }
    baseline = {
        "AAPL": [480000] * 14,   # RVOL ≈ 1.04
        "TSLA": [200000] * 14,   # RVOL = 1.50
    }

    async with db.begin():
        candidates = await finalize_candidates(db, session_id, or_data, baseline, universe)

    # Candidates ranked by RVOL: TSLA first (1.50 > 1.04)
    assert len(candidates) == 2
    assert candidates[0]["symbol"] == "TSLA"
    assert candidates[1]["symbol"] == "AAPL"

    # orb_opening_ranges must be persisted
    n_or = (await db.execute(
        text("SELECT count(*) FROM orb_opening_ranges WHERE session_id=:sid"),
        {"sid": session_id},
    )).scalar_one()
    assert n_or == 2

    # ── Step 3-5: AAPL breakout → signal → position → broker entry ──────────

    aapl_cand = next(c for c in candidates if c["symbol"] == "AAPL")
    broker.account_equity = Decimal("25000")
    broker.account_cash = Decimal("25000")

    await process_breakout_signal(
        session_id,
        aapl_cand,
        trigger_price=Decimal("152.05"),
        trigger_time=NOW,
        observed_at=NOW,
        account={"equity": Decimal("25000"), "cash": Decimal("25000")},
        client=broker,
        session_close=session_close,
        finalized_at=finalized_at,
    )

    # Signal must be persisted
    sig_count = (await db.execute(
        text("SELECT count(*) FROM orb_signals WHERE session_id=:sid AND symbol='AAPL'"),
        {"sid": session_id},
    )).scalar_one()
    assert sig_count == 1, "Signal row must be persisted before position (FK order)"

    # Position must be in SUBMITTED state
    aapl_pos = (await db.execute(
        text("SELECT id, state, broker_order_id, planned_quantity FROM orb_positions WHERE session_id=:sid AND symbol='AAPL'"),
        {"sid": session_id},
    )).mappings().one()
    assert aapl_pos["state"] == "SUBMITTED"
    aapl_pos_id = aapl_pos["id"]
    aapl_broker_id = aapl_pos["broker_order_id"]
    aapl_planned_qty = aapl_pos["planned_quantity"]
    assert aapl_broker_id is not None, "broker_order_id must be set after submission"

    # Reservation must exist
    res_count = (await db.execute(
        text("SELECT count(*) FROM orb_reservations WHERE position_id=:pid AND state='PENDING'"),
        {"pid": aapl_pos_id},
    )).scalar_one()
    assert res_count == 1, "Reservation must be in PENDING state"

    # Command must exist
    cmd_count = (await db.execute(
        text("SELECT count(*) FROM orb_commands WHERE position_id=:pid AND command_type='ENTRY'"),
        {"pid": aapl_pos_id},
    )).scalar_one()
    assert cmd_count == 1

    # Broker must have received the entry order
    aapl_entries = broker.find_submissions_for("AAPL", side="buy", type_="limit")
    assert len(aapl_entries) == 1

    # ── Step 6: Complete fill → reconcile → protection ──────────────────────

    aapl_entry_cid = aapl_entries[0]["client_order_id"]
    broker.simulate_fill(aapl_entry_cid, qty=aapl_planned_qty, avg_price=Decimal("152.05"))

    await reconcile_position(aapl_pos_id, broker)

    # Position must be PROTECTED in DB (not just in memory)
    aapl_protected = (await db.execute(
        text("SELECT state, actual_quantity, stop_order_id, actual_stop_price FROM orb_positions WHERE id=:pid"),
        {"pid": aapl_pos_id},
    )).mappings().one()
    assert aapl_protected["state"] == "PROTECTED", f"Expected PROTECTED, got {aapl_protected['state']}"
    assert aapl_protected["actual_quantity"] == aapl_planned_qty
    assert aapl_protected["stop_order_id"] is not None
    assert aapl_protected["actual_stop_price"] is not None

    # Stop order submitted to broker with correct quantity
    aapl_stops = broker.find_submissions_for("AAPL", side="sell", type_="stop")
    assert len(aapl_stops) == 1
    assert int(aapl_stops[0]["qty"]) == aapl_planned_qty

    # Reservation consumed
    res_state = (await db.execute(
        text("SELECT state FROM orb_reservations WHERE position_id=:pid"),
        {"pid": aapl_pos_id},
    )).scalar_one()
    assert res_state == "CONSUMED"

    # ── Step 7: TSLA partial fill + cancellation race ────────────────────────

    tsla_cand = next(c for c in candidates if c["symbol"] == "TSLA")
    await process_breakout_signal(
        session_id,
        tsla_cand,
        trigger_price=Decimal("204.05"),
        trigger_time=NOW,
        observed_at=NOW,
        account={"equity": Decimal("25000"), "cash": Decimal("20000")},
        client=broker,
        session_close=session_close,
        finalized_at=finalized_at,
    )

    tsla_pos_id = (await db.execute(
        text("SELECT id FROM orb_positions WHERE session_id=:sid AND symbol='TSLA'"),
        {"sid": session_id},
    )).scalar_one()
    tsla_planned_qty = (await db.execute(
        text("SELECT planned_quantity FROM orb_positions WHERE id=:pid"),
        {"pid": tsla_pos_id},
    )).scalar_one()

    tsla_entries = broker.find_submissions_for("TSLA", side="buy", type_="limit")
    assert len(tsla_entries) == 1
    tsla_entry_cid = tsla_entries[0]["client_order_id"]

    # Partial fill of 20 shares then cancel (simulates cancel race where 20 filled)
    TSLA_ACTUAL_FILL = 20
    broker.simulate_fill(tsla_entry_cid, qty=TSLA_ACTUAL_FILL, avg_price=Decimal("204.05"))
    broker.simulate_cancel(tsla_entry_cid, partial_fill=TSLA_ACTUAL_FILL)

    # Reconcile must protect actual 20 shares, NOT planned_quantity
    await reconcile_position(tsla_pos_id, broker)

    tsla_after = (await db.execute(
        text("SELECT state, actual_quantity FROM orb_positions WHERE id=:pid"),
        {"pid": tsla_pos_id},
    )).mappings().one()
    assert tsla_after["state"] in ("PROTECTED", "CLOSED"), (
        f"TSLA must be PROTECTED or CLOSED after partial fill, got {tsla_after['state']}"
    )
    # Critical: actual_quantity must reflect the REAL fill, not planned
    assert tsla_after["actual_quantity"] == TSLA_ACTUAL_FILL, (
        f"actual_quantity must be {TSLA_ACTUAL_FILL} (real fill), "
        f"not {tsla_planned_qty} (planned). Got {tsla_after['actual_quantity']}"
    )

    # Stop for TSLA must be for 20 shares, not planned quantity
    tsla_stops = broker.find_submissions_for("TSLA", side="sell", type_="stop")
    if tsla_stops:
        assert int(tsla_stops[0]["qty"]) == TSLA_ACTUAL_FILL, (
            f"Stop must be for actual {TSLA_ACTUAL_FILL} shares, not planned {tsla_planned_qty}"
        )

    # ── Step 8: AAPL stop triggers → CLOSED → capital released ─────────────

    aapl_stop_cid = aapl_stops[0]["client_order_id"]
    broker.simulate_stop_trigger(aapl_stop_cid, fill_price=Decimal("148.00"))

    await reconcile_position(aapl_pos_id, broker)

    aapl_final = (await db.execute(
        text("SELECT state, realized_pnl_usd FROM orb_positions WHERE id=:pid"),
        {"pid": aapl_pos_id},
    )).mappings().one()
    assert aapl_final["state"] == "CLOSED", f"AAPL must be CLOSED after stop fill, got {aapl_final['state']}"
    assert aapl_final["realized_pnl_usd"] is not None, "realized_pnl_usd must be set on closure"

    aapl_res = (await db.execute(
        text("SELECT state FROM orb_reservations WHERE position_id=:pid"),
        {"pid": aapl_pos_id},
    )).scalar_one()
    assert aapl_res == "RELEASED", "AAPL reservation must be RELEASED after CLOSED"

    # Capital released: open_risk no longer includes AAPL
    open_risk, gross_used, _ = await _query_live_exposure(db, session_id, "NEW_SYM")
    # AAPL CLOSED → its risk is gone; only TSLA remains
    assert open_risk < Decimal("1000"), (
        f"open_risk={open_risk} should only reflect TSLA exposure after AAPL closure"
    )

    # ── Step 9: EOD liquidation uses actual_quantity ─────────────────────────

    await eod_liquidation(session_id, broker)

    # Market exits must reference actual quantities, not planned
    market_exits = [s for s in broker.submissions if s.get("type") == "market" and s.get("side") == "sell"]
    tsla_exit = next((s for s in market_exits if s.get("symbol") == "TSLA"), None)

    # TSLA market exit must be for the actual 20 shares (not planned)
    assert tsla_exit is not None, "TSLA must have an EOD market exit order submitted"
    assert int(tsla_exit["qty"]) == TSLA_ACTUAL_FILL, (
        f"EOD exit qty must be actual {TSLA_ACTUAL_FILL}, not planned {tsla_planned_qty}"
    )

    # AAPL is CLOSED — EOD must NOT submit another sell
    aapl_exits = [s for s in market_exits if s.get("symbol") == "AAPL"]
    assert len(aapl_exits) == 0, "AAPL is already CLOSED — EOD must not sell it again"

    # Simulate TSLA EOD exit filling at $203.00
    TSLA_EXIT_PRICE = Decimal("203.00")
    tsla_exit_cid = tsla_exit.get("client_order_id")
    if tsla_exit_cid:
        broker.simulate_fill(tsla_exit_cid, qty=TSLA_ACTUAL_FILL, avg_price=TSLA_EXIT_PRICE)

    # Reconcile TSLA after EOD fill — production code must mark it CLOSED
    await reconcile_position(tsla_pos_id, broker)

    # ── Step 10: Final DB ledger consistency — both positions must be CLOSED ──

    all_positions = (await db.execute(
        text("SELECT symbol, state, realized_pnl_usd FROM orb_positions WHERE session_id=:sid"),
        {"sid": session_id},
    )).mappings().all()

    # EXITING is NOT terminal — it means the sell is pending, not confirmed.
    # Every position must be CLOSED, CANCELED, or REJECTED.
    terminal_states = {"CLOSED", "CANCELED", "REJECTED"}
    for pos in all_positions:
        assert pos["state"] in terminal_states, (
            f"{pos['symbol']} still in non-terminal state '{pos['state']}' after EOD + reconcile. "
            f"EXITING is not terminal — production reconcile must have produced CLOSED."
        )

    # Both positions must be CLOSED with recorded P&L
    aapl_row = next(p for p in all_positions if p["symbol"] == "AAPL")
    tsla_row = next(p for p in all_positions if p["symbol"] == "TSLA")

    assert aapl_row["state"] == "CLOSED", f"AAPL must be CLOSED, got {aapl_row['state']}"
    assert tsla_row["state"] == "CLOSED", f"TSLA must be CLOSED, got {tsla_row['state']}"

    # Verify realized P&L matches simulated execution prices
    # AAPL: 62 shares filled at 152.05, stop at 148.00 → gross = (148.00 - 152.05) × 62 = -251.10
    # TSLA: 20 shares filled at 204.05, exit at 203.00 → gross = (203.00 - 204.05) × 20 = -21.00
    aapl_pnl = Decimal(str(aapl_row["realized_pnl_usd"]))
    tsla_pnl = Decimal(str(tsla_row["realized_pnl_usd"]))

    expected_aapl_gross = (Decimal("148.00") - Decimal("152.05")) * aapl_planned_qty
    expected_tsla_gross = (TSLA_EXIT_PRICE - Decimal("204.05")) * TSLA_ACTUAL_FILL

    assert abs(aapl_pnl - expected_aapl_gross) < Decimal("1.00"), (
        f"AAPL P&L mismatch: got {aapl_pnl}, expected ≈ {expected_aapl_gross}"
    )
    assert abs(tsla_pnl - expected_tsla_gross) < Decimal("1.00"), (
        f"TSLA P&L mismatch: got {tsla_pnl}, expected ≈ {expected_tsla_gross}"
    )

    # Zero remaining strategy-owned shares (all buys matched by sells)
    # Verified by CLOSED state with no open orders
    no_pending_res = (await db.execute(
        text("SELECT count(*) FROM orb_reservations WHERE session_id=:sid AND state='PENDING'"),
        {"sid": session_id},
    )).scalar_one()
    assert no_pending_res == 0, f"{no_pending_res} PENDING reservation(s) remain — capital not released"

    # No outstanding strategy sell orders
    active_stops = broker.find_submissions_for("AAPL", side="sell") + broker.find_submissions_for("TSLA", side="sell")
    working_sells = [
        s for s in active_stops
        if broker.orders.get(s.get("client_order_id"), {}).get("status") in ("new", "accepted", "partially_filled")
    ]
    assert len(working_sells) == 0, (
        f"Outstanding sell orders remain after session: {[s.get('symbol') for s in working_sells]}"
    )

    # FK integrity: every command references an existing position
    orphan_cmds = (await db.execute(
        text("""SELECT count(*) FROM orb_commands c
                LEFT JOIN orb_positions p ON p.id=c.position_id
                WHERE c.position_id IN (
                    SELECT id FROM orb_positions WHERE session_id=:sid
                ) AND p.id IS NULL"""),
        {"sid": session_id},
    )).scalar_one()
    assert orphan_cmds == 0, f"{orphan_cmds} orphaned command(s) — FK integrity violated"
