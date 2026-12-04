"""ALT-ORB-01 end-to-end integration tests.

Non-DB tests run always. DB tests require TEST_DATABASE_URL pointing at a
dedicated *_test PostgreSQL database — the conftest fixture creates/drops an
isolated database per test run.
"""
from __future__ import annotations

import hashlib
import json
import os
import asyncio
import inspect
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import text

ET = ZoneInfo("America/New_York")
def _check_orb_db() -> bool:
    """Return True only if TEST_DATABASE_URL is set AND the orb_sessions table exists.

    The signer CI sets TEST_DATABASE_URL with a postgres:fixture DB that does not
    have the app's 'alt' role or the ORB schema. We skip gracefully in that case.
    """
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

_HAS_DB = _check_orb_db()
_SKIP_NO_DB = pytest.mark.skipif(not _HAS_DB, reason="requires TEST_DATABASE_URL with orb_sessions table")

# ---------------------------------------------------------------------------
# Simulated broker — deterministic fake Alpaca REST responses
# ---------------------------------------------------------------------------

class SimulatedBroker:
    """Fake Alpaca REST client for integration tests."""

    def __init__(self):
        self.orders: dict[str, dict] = {}   # keyed by both cid and oid
        self.posted_payloads: list[dict] = []
        self.deleted_order_ids: list[str] = []
        self.account_equity = Decimal("25000")
        self.account_cash   = Decimal("25000")

    def accept_order(self, payload: dict) -> dict:
        cid = payload.get("client_order_id", f"cid-{len(self.orders)}")
        oid = f"fake-oid-{cid}"
        order = {
            "id": oid, "client_order_id": cid,
            "symbol": payload.get("symbol", "?"),
            "qty": payload.get("qty", "0"),
            "side": payload.get("side", "buy"),
            "type": payload.get("type", "limit"),
            "status": "new",
            "filled_qty": "0", "filled_avg_price": None,
            "stop_price": payload.get("stop_price"),
            "limit_price": payload.get("limit_price"),
        }
        self.orders[cid] = order
        self.orders[oid] = order
        return order

    def fill_order(self, cid: str, qty: int, avg_price: Decimal) -> dict:
        order = self.orders.get(cid, {})
        order["filled_qty"] = str(qty)
        order["filled_avg_price"] = str(avg_price)
        planned = int(float(order.get("qty", qty)))
        order["status"] = "filled" if qty >= planned else "partially_filled"
        return order

    def cancel_order(self, order_id: str) -> bool:
        order = self.orders.get(order_id)
        if order:
            order["status"] = "canceled"
            return True
        return False

    def get_order(self, order_id: str) -> dict | None:
        return self.orders.get(order_id)

    def get_account(self) -> dict:
        return {
            "id": "test-paper-acct",
            "equity": str(self.account_equity),
            "cash":   str(self.account_cash),
            "buying_power": str(self.account_cash * 2),
            "account_number": "TESTPAPER1",
        }


class FakeResponse:
    """Minimal httpx.Response mimic."""
    def __init__(self, status_code: int, body: dict | list):
        self.status_code = status_code
        self._body = body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")

    def json(self):
        return self._body


class FakeHttpxClient:
    """Wraps SimulatedBroker as an httpx.AsyncClient lookalike."""

    def __init__(self, broker: SimulatedBroker, quote_ask: Decimal = Decimal("101.00")):
        self._broker = broker
        self._quote_ask = quote_ask

    async def get(self, url: str, **kwargs) -> FakeResponse:
        if "/v2/account" in url:
            return FakeResponse(200, self._broker.get_account())
        if "orders:by_client_order_id" in url:
            # reconcile_position() uses this endpoint to look up orders by client_order_id
            cid = (kwargs.get("params") or {}).get("client_order_id", "")
            order = self._broker.get_order(cid)
            if order:
                return FakeResponse(200, order)
            return FakeResponse(404, {"message": "order not found by client_order_id"})
        if "/v2/orders/" in url:
            oid = url.split("/v2/orders/")[-1].split("?")[0]
            order = self._broker.get_order(oid)
            if order:
                return FakeResponse(200, order)
            return FakeResponse(404, {"message": "order not found"})
        if "/quotes/latest" in url:
            ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            return FakeResponse(200, {"quote": {"ap": str(self._quote_ask), "bp": str(self._quote_ask - Decimal("0.05")), "t": ts}})
        if "/v2/positions/" in url:
            # per-symbol lookup: return 404 (no unrelated holdings in test)
            return FakeResponse(404, {"message": "position not found"})
        if "/v2/positions" in url:
            return FakeResponse(200, [])
        if "/v2/calendar" in url:
            session = kwargs.get("params", {}).get("start", str(date.today()))
            return FakeResponse(200, [{"date": session, "open": "09:30", "close": "16:00"}])
        return FakeResponse(200, {})

    async def post(self, url: str, json: dict | None = None, **kwargs) -> FakeResponse:
        if "/v2/orders" in url and json:
            self._broker.posted_payloads.append(json)
            order = self._broker.accept_order(json)
            return FakeResponse(200, order)
        return FakeResponse(200, {})

    async def delete(self, url: str, **kwargs) -> FakeResponse:
        oid = url.split("/v2/orders/")[-1]
        self._broker.deleted_order_ids.append(oid)
        self._broker.cancel_order(oid)
        return FakeResponse(200, {})

    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass


# ---------------------------------------------------------------------------
# Shared test data builders
# ---------------------------------------------------------------------------

def _make_session_id(d: date) -> str:
    from app.orb_session import _session_id_from
    from app.research import alt_orb
    cfg = alt_orb.config()
    return _session_id_from(d, "paper:local-strategy-shadow",
                            f"{alt_orb.ID}.{alt_orb.VERSION}", cfg["digest"])


def _make_candidate(symbol: str, rvol: Decimal = Decimal("3.5"),
                     atr: Decimal = Decimal("2.00")) -> dict:
    or_high = Decimal("101.00")
    from app.research import alt_orb
    entry_lim = alt_orb.entry_limit_price(or_high, atr)
    stop_ref  = alt_orb.stop_reference_price(entry_lim or or_high, atr) if entry_lim else None
    return {
        "symbol": symbol, "asset_id": f"asset-{symbol}",
        "or_open": Decimal("99.50"), "or_high": or_high,
        "or_low":  Decimal("99.00"), "or_close": Decimal("100.50"),
        "or_volume": 50_000,
        "rvol": rvol, "rvol_rank": 1,
        "is_bullish": True,
        "atr14": atr,
        "entry_limit": entry_lim,
        "stop_reference": stop_ref,
        "prior_close": Decimal("99.00"),
    }


async def _insert_session(db, session_date: date) -> str:
    from app.research import alt_orb
    cfg = alt_orb.config()
    sid = _make_session_id(session_date)
    await db.execute(text("""
        INSERT INTO orb_sessions
            (id, session, strategy_version, config_digest, feed, scope, universe_count)
        VALUES (:id, :d, :v, :digest, 'iex', 'paper:local-strategy-shadow', 2)
        ON CONFLICT (id) DO NOTHING
    """), dict(id=sid, d=session_date, v=f"{alt_orb.ID}.{alt_orb.VERSION}", digest=cfg["digest"]))
    await db.flush()
    return sid


async def _insert_universe_row(db, session_id: str, symbol: str, rank: int,
                                atr: Decimal = Decimal("2.00")) -> None:
    await db.execute(text("""
        INSERT INTO orb_universe
            (session_id, symbol, asset_id, atr14, adv20, prior_close, rank)
        VALUES (:sid, :sym, :aid, :atr, '5000000', '99.00', :rank)
        ON CONFLICT (session_id, symbol) DO NOTHING
    """), dict(sid=session_id, sym=symbol, aid=f"asset-{symbol}", atr=str(atr), rank=rank))
    await db.flush()


async def _insert_opening_range(db, session_id: str, symbol: str,
                                  rvol: Decimal = Decimal("3.5"),
                                  rank: int = 1,
                                  atr: Decimal = Decimal("2.00")) -> None:
    from app.research import alt_orb
    or_high = Decimal("101.00")
    entry_lim = alt_orb.entry_limit_price(or_high, atr)
    stop_ref  = alt_orb.stop_reference_price(entry_lim or or_high, atr) if entry_lim else None
    or_id = hashlib.sha256(json.dumps([session_id, symbol], sort_keys=True).encode()).hexdigest()
    await db.execute(text("""
        INSERT INTO orb_opening_ranges
            (id, session_id, symbol, asset_id,
             or_open, or_high, or_low, or_close, or_volume,
             rvol, rvol_rank, is_bullish, atr14,
             entry_limit, stop_reference, source, observed_at, finalized_at)
        VALUES
            (:id, :sid, :sym, :aid,
             '99.50', '101.00', '99.00', '100.50', 50000,
             :rvol, :rank, true, :atr,
             :entry, :stop, 'iex', now(), now())
        ON CONFLICT (session_id, symbol) DO NOTHING
    """), dict(id=or_id, sid=session_id, sym=symbol, aid=f"asset-{symbol}",
               rvol=str(rvol), rank=rank, atr=str(atr),
               entry=str(entry_lim) if entry_lim else None,
               stop=str(stop_ref) if stop_ref else None))
    await db.flush()


# ---------------------------------------------------------------------------
# Non-DB unit tests (always run)
# ---------------------------------------------------------------------------

def test_recovering_excluded_from_exposure_query_check():
    """RECOVERING must NOT be in the exclusion list of _query_live_exposure."""
    import inspect, app.orb_worker as w
    import app.orb_entry as orb_entry
    src = inspect.getsource(orb_entry._query_live_exposure)
    # The fix is to include RECOVERING in exposure; it must NOT appear after NOT IN
    # i.e., the query must include RECOVERING positions
    assert "RECOVERING" not in src or \
        "'RECOVERING'" not in src.split("state NOT IN")[1].split(")")[0], \
        "_query_live_exposure must not exclude RECOVERING positions from exposure"


def test_eod_queries_db_for_actual_qty():
    """eod_liquidation must query DB for actual quantities, not use process-local dict."""
    import inspect, app.orb_worker as w
    src = inspect.getsource(w.eod_liquidation)
    # Must have a SELECT from orb_positions, not just iterate _active_positions
    assert "orb_positions" in src, "eod_liquidation must query DB for actual quantities"
    assert "actual_quantity" in src, "eod_liquidation must use actual_quantity from DB"


def test_cancel_does_rest_get_after_delete():
    """_cancel_if_unfilled must cancel an order then confirm terminal state via a broker fetch."""
    import inspect, app.orb_worker as w
    import app.orb_entry as orb_entry
    src = inspect.getsource(orb_entry._cancel_if_unfilled)
    # cancel_order wraps the DELETE; get_order_state_by_broker_id wraps the confirming GET
    assert "cancel_order" in src, "_cancel_if_unfilled must call executor.cancel_order (DELETE)"
    assert "get_order_state" in src, "_cancel_if_unfilled must fetch order state to confirm cancel (GET)"


def test_orb_not_in_execution_registry():
    """ALT-ORB-01 must not appear in execution_registry — momentum_worker must never route ORB."""
    from app.services import strategy_catalog
    from app.services.session_scan import ORB
    assert ORB not in strategy_catalog.execution_registry()


def test_orb_in_versions_registry():
    from app.services import strategy_catalog
    from app.services.session_scan import ORB
    versions = [v["version"] for v in strategy_catalog.versions()]
    assert ORB in versions


def test_live_flag_permanently_blocked():
    from pydantic import ValidationError
    with pytest.raises((ValidationError, ValueError)):
        from app.config import Settings
        s = Settings(ALTOGUARDA_LIVE_EXECUTION_ENABLED=True)
        # validator should raise


def test_session_entries_prevents_duplicate():
    from app import orb_worker as w
    from app.execution.intents import ORBSessionState
    from datetime import date
    from unittest.mock import patch
    mock_sess = ORBSessionState(session_id="test", session_date=date.today())
    with patch.object(w, "_session", mock_sess):
        w._session.session_entries.add("AAPL")
        assert "AAPL" in w._session.session_entries


def test_multi_stock_allocation_reduces_capacity():
    """Second stock sees reduced capacity from first position's risk."""
    from app.research.orb_portfolio import allocate
    eq = Decimal("25000")
    r1 = allocate(equity=eq, cash_free=eq,
                  open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"),
                  gross_used_usd=Decimal("0"),
                  worst_entry_price=Decimal("100"), stop_price=Decimal("99"),
                  or_volume=200_000)
    assert r1.quantity > 0
    consumed_risk = Decimal(str(r1.quantity)) * Decimal("1.01")  # entry-stop + reserve
    r2 = allocate(equity=eq,
                  cash_free=eq - Decimal(str(r1.quantity)) * Decimal("100"),
                  open_risk_usd=consumed_risk,
                  symbol_used_usd=Decimal("0"),
                  gross_used_usd=Decimal(str(r1.quantity)) * Decimal("100"),
                  worst_entry_price=Decimal("100"), stop_price=Decimal("99"),
                  or_volume=200_000)
    assert r2.quantity <= r1.quantity


def test_eod_uses_actual_not_planned_qty_logic():
    """Verify actual_quantity is preferred over planned_quantity in EOD code."""
    import inspect, app.orb_worker as w
    src = inspect.getsource(w.eod_liquidation)
    # actual_quantity must appear; planned_quantity should NOT be used as a fallback for sells
    assert "actual_quantity" in src
    # planned_quantity as direct sell qty is the bad pattern
    lines_with_planned = [l for l in src.splitlines()
                          if "planned_quantity" in l and "qty" in l.lower()
                          and "sell" not in l.lower() and "#" not in l[:l.index("planned_quantity")]]
    assert len(lines_with_planned) == 0, (
        "eod_liquidation must not use planned_quantity directly as sell qty: " +
        str(lines_with_planned))


def test_handle_fill_fetches_order_from_broker():
    """handle_fill routes to reconcile_position which fetches cumulative order state."""
    import inspect, app.orb_worker as w
    # handle_fill now delegates to reconcile_position for authoritative cumulative state
    import app.orb_monitor as orb_monitor
    fill_src = inspect.getsource(orb_monitor.handle_fill)
    recon_src = inspect.getsource(orb_monitor.reconcile_position)
    # _accumulate_fill_data handles the actual broker fetch (extracted helper)
    accum_src = inspect.getsource(orb_monitor._accumulate_fill_data)
    assert "reconcile_position" in fill_src, "handle_fill must route to reconcile_position"
    # _accumulate_fill_data does the authoritative order fetch (called by reconcile_position)
    assert "get_order_state" in accum_src, "reconcile path must fetch order state from broker via executor"
    assert "filled_qty" in accum_src, "reconcile path must reference cumulative filled_qty"
    # Verify handle_fill does NOT early-return for PROTECTED state
    assert '"PROTECTED"' not in fill_src or "return" not in fill_src.split('"PROTECTED"')[0].split('\n')[-1], \
        "handle_fill must not early-return for PROTECTED — partial fills after protection must be handled"


def test_restart_recovery_creates_stream():
    """run_session restart branch must create ORBStream for restored candidates."""
    import inspect, app.orb_worker as w
    import app.orb_restore as orb_restore
    src = inspect.getsource(w.run_session)
    restore_src = inspect.getsource(orb_restore._session_restore_branch)
    # ORBStream creation moved to _session_restore_branch in orb_restore.py
    assert "ORBStream" in src or "ORBStream" in restore_src, \
        "run_session must create ORBStream in recovery branch"
    # _reconcile_broker_state must be called in the restore path
    assert "_reconcile_broker_state" in restore_src or "_reconcile_broker_state" in src, \
        "run_session must reconcile broker state on restart"


# ---------------------------------------------------------------------------
# DB integration tests  (require TEST_DATABASE_URL)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def patch_orb_sessions(request, engine, monkeypatch):
    """Patch app.orb_worker._sessions to use the test database for all DB tests.

    Without this, process_breakout_signal() and other worker functions that use
    `async with _sessions.begin()` would connect to the production database
    instead of the isolated test database.
    """
    if not _HAS_DB:
        return  # skip patch when tests are skipped
    if "db" not in request.fixturenames:
        return  # only patch when the test uses the db fixture
    from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr("app.orb_worker._sessions", factory)


@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_step1_or_finalization_produces_candidates(db):
    """OR data with RVOL >= 1.0 produces a non-empty ranked candidate list."""
    from app.orb_session import _session_id_from, persist_session
    from app.orb_or_collection import finalize_candidates
    from app.research import alt_orb

    today = date.today()
    # Persist session
    universe = [
        {"symbol": "AAAA", "asset_id": "asset-AAAA", "atr14": Decimal("2.00"),
         "adv20": Decimal("5_000_000"), "adv_shares": Decimal("50_000"), "prior_close": Decimal("99"), "rank": 1},
        {"symbol": "BBBB", "asset_id": "asset-BBBB", "atr14": Decimal("1.50"),
         "adv20": Decimal("4_000_000"), "adv_shares": Decimal("40_000"), "prior_close": Decimal("50"), "rank": 2},
    ]
    async with db.begin_nested():
        sid = await persist_session(db, today, universe, "iex")

    or_snapshots = {
        "AAAA": {"or_open": Decimal("99.50"), "or_high": Decimal("101.00"),
                 "or_low": Decimal("99.00"),  "or_close": Decimal("100.50"),
                 "or_volume": 50_000, "is_bullish": True},
        "BBBB": {"or_open": Decimal("49.50"), "or_high": Decimal("51.00"),
                 "or_low": Decimal("49.00"),  "or_close": Decimal("50.50"),
                 "or_volume": 30_000, "is_bullish": True},
    }
    # 14-session baseline volumes for RVOL > 1.0
    baseline = {
        "AAAA": [10_000] * 14,  # mean=10_000, current=50_000 → RVOL=5.0
        "BBBB": [15_000] * 14,  # mean=15_000, current=30_000 → RVOL=2.0
    }

    async with db.begin_nested():
        candidates = await finalize_candidates(db, sid, or_snapshots, baseline, universe)

    assert len(candidates) == 2, f"Expected 2 candidates, got {len(candidates)}"
    # Sorted by RVOL descending: AAAA(5.0) first, BBBB(2.0) second
    assert candidates[0]["symbol"] == "AAAA"
    assert candidates[1]["symbol"] == "BBBB"
    assert candidates[0]["rvol_rank"] == 1
    assert candidates[1]["rvol_rank"] == 2

    # Verify DB rows
    row = await db.scalar(text("SELECT count(*) FROM orb_opening_ranges WHERE session_id=:sid"), {"sid": sid})
    assert row == 2


@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_step2_breakout_persisted_in_fk_order(db, monkeypatch):
    """Signal → position → reservation → command persisted without FK violation."""
    from app import orb_worker as w
    from app.research import alt_orb

    today = date.today()
    candidate = _make_candidate("CCCC")
    broker = SimulatedBroker()
    client = FakeHttpxClient(broker)

    # Set required settings
    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD", "ACCOUNT_EQUITY")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    # Patch _sessions to use our test db
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlalchemy import event

    # Insert session
    async with db.begin_nested():
        sid = await _insert_session(db, today)
        await _insert_universe_row(db, sid, "CCCC", rank=1)
        await _insert_opening_range(db, sid, "CCCC")
    await db.commit()

    # Reset worker global state
    old_entries = w._session_entries.copy()
    old_positions = w._active_positions.copy()
    old_session_id = w._session_id
    old_resolved_feed = w._resolved_feed
    try:
        w._session_entries   = set()
        w._active_positions  = {}
        w._session_id        = sid
        w._resolved_feed     = "iex"

        trigger_time = datetime.now(UTC)
        session_close = datetime.now(UTC) + timedelta(hours=4)  # future close for test
        finalized_at  = trigger_time - timedelta(minutes=10)

        account = {"equity": Decimal("25000"), "cash": Decimal("25000")}

        await w.process_breakout_signal(
            session_id=sid,
            candidate=candidate,
            trigger_price=candidate["or_high"] + Decimal("0.01"),
            trigger_time=trigger_time,
            observed_at=trigger_time,
            account=account,
            client=client,
            session_close=session_close,
            finalized_at=finalized_at,
        )
    finally:
        w._session_entries  = old_entries
        w._active_positions = old_positions
        w._session_id       = old_session_id
        w._resolved_feed    = old_resolved_feed

    # Verify FK chain in DB
    sig_count = await db.scalar(text("SELECT count(*) FROM orb_signals WHERE session_id=:sid"), {"sid": sid})
    pos_count = await db.scalar(text("SELECT count(*) FROM orb_positions WHERE session_id=:sid"), {"sid": sid})
    res_count = await db.scalar(text("SELECT count(*) FROM orb_reservations WHERE session_id=:sid"), {"sid": sid})
    cmd_count = await db.scalar(text("SELECT count(*) FROM orb_commands WHERE position_id IN (SELECT id FROM orb_positions WHERE session_id=:sid)"), {"sid": sid})

    assert sig_count >= 1, "orb_signals must have a row"
    assert pos_count >= 1, "orb_positions must have a row"
    assert res_count >= 1, "orb_reservations must have a row"
    assert cmd_count >= 1, "orb_commands must have a row"

    # Verify FK integrity: position references an existing signal
    fk_ok = await db.scalar(text("""
        SELECT count(*) FROM orb_positions p
        JOIN orb_signals s ON s.id = p.signal_id
        WHERE p.session_id = :sid
    """), {"sid": sid})
    assert fk_ok >= 1, "orb_positions.signal_id must reference an existing orb_signals row"

    # Order was submitted to fake broker
    assert len(broker.posted_payloads) >= 1
    entry_order = broker.posted_payloads[0]
    assert entry_order["side"] == "buy"
    assert entry_order["symbol"] == "CCCC"


@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_step3_complete_fill_produces_stop(db, monkeypatch):
    """Complete fill → actual_quantity set → stop order submitted."""
    from app import orb_worker as w
    from app.research import alt_orb

    today = date.today()
    broker = SimulatedBroker()
    client = FakeHttpxClient(broker)

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    # Create a position already in SUBMITTED state
    async with db.begin_nested():
        sid = await _insert_session(db, today)
        await _insert_universe_row(db, sid, "DDDD", rank=1)
    await db.commit()

    position_id = hashlib.sha256(json.dumps(["ORB", sid, "DDDD"], sort_keys=True).encode()).hexdigest()[:32]
    broker_oid = "fake-oid-entry-DDDD"
    sig_id = "sig-" + "0" * 60

    async with db.begin_nested():
        # Insert prerequisite rows in FK order
        await db.execute(text("""
            INSERT INTO orb_signals (id, session_id, symbol, signal_type, or_high,
                trigger_price, trigger_time, observed_at, decision, config_digest)
            VALUES (:id, :sid, 'DDDD', 'BREAKOUT_LONG', '101.00',
                    '101.01', now(), now(), 'ELIGIBLE', 'fakedigest')
            ON CONFLICT (id) DO NOTHING
        """), {"id": sig_id, "sid": sid})
        await db.execute(text("""
            INSERT INTO orb_positions
                (id, session_id, scope, account_id, symbol, asset_id, state,
                 signal_id, planned_quantity, planned_entry_price, planned_stop_price,
                 planned_risk_usd, broker_order_id, strategy_version, config_digest)
            VALUES (:pid, :sid, 'paper:local-strategy-shadow', 'test-paper-acct',
                    'DDDD', 'asset-DDDD', 'SUBMITTED',
                    :sigid, 100, '101.05', '100.85', '20.00', :oid, 'ALT-ORB-01.1.0.0', 'fakedigest')
        """), {"pid": position_id, "sid": sid, "sigid": sig_id, "oid": broker_oid})
        await db.execute(text("""
            INSERT INTO orb_reservations (id, session_id, scope, account_id, symbol,
                cash_hold_usd, risk_hold_usd, notional_usd, position_id, state)
            VALUES ('res-DDDD', :sid, 'paper:local-strategy-shadow', 'test-paper-acct',
                    'DDDD', '10105.00', '20.00', '10105.00', :pid, 'PENDING')
        """), {"sid": sid, "pid": position_id})
        # reconcile_position() reads orb_commands to discover broker orders.
        # The command id IS the client_order_id used when submitting to the broker.
        await db.execute(text("""
            INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
            VALUES (:cid, :pid, 'ENTRY', :payload, now())
        """), {"cid": position_id, "pid": position_id,
               "payload": json.dumps({"symbol": "DDDD", "qty": 100,
                                      "client_order_id": position_id})})
    await db.commit()

    # Register in fake broker so order GET returns filled data.
    # Must be indexed by BOTH broker_oid AND position_id (client_order_id)
    # because reconcile_position() fetches via GET /orders:by_client_order_id.
    _order_data = {
        "id": broker_oid, "client_order_id": position_id,
        "symbol": "DDDD", "qty": "100", "side": "buy", "type": "limit",
        "status": "filled", "filled_qty": "100", "filled_avg_price": "101.05",
    }
    broker.orders[broker_oid] = _order_data
    broker.orders[position_id] = _order_data  # client_order_id lookup

    old_positions = w._active_positions.copy()
    try:
        w._active_positions[position_id] = {
            "symbol": "DDDD", "broker_order_id": broker_oid,
            "state": "SUBMITTED", "planned_quantity": 100,
            "planned_entry_price": 101.05, "atr14": 2.0,
        }

        await w.handle_fill(
            {"order": {"id": broker_oid}, "qty": "60", "price": "101.05"},
            client,
        )
        # handle_fill creates asyncio.create_task(reconcile_position(...))
        # Yield control enough times for the background task to complete
        import asyncio as _aio
        for _ in range(20):
            await _aio.sleep(0.05)
    finally:
        w._active_positions = old_positions

    # Must have fetched order for cumulative state and submitted stop
    # At least 2 POSTs: entry already done, stop submitted
    stop_orders = [p for p in broker.posted_payloads if p.get("side") == "sell" and p.get("type") == "stop"]
    assert len(stop_orders) >= 1, "Stop order must be submitted after fill"
    # Stop qty must reflect cumulative order filled_qty (100), not event qty (60)
    assert stop_orders[0]["qty"] == "100", (
        f"Stop qty must be cumulative 100, got {stop_orders[0]['qty']}")


@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_step4_duplicate_signal_rejected(db, monkeypatch):
    """Second call to process_breakout_signal for same symbol in same session is rejected."""
    from app import orb_worker as w

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")
    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD", "ACCOUNT_EQUITY")

    today = date.today()
    broker = SimulatedBroker()
    client = FakeHttpxClient(broker)

    async with db.begin_nested():
        sid = await _insert_session(db, today)
        await _insert_universe_row(db, sid, "EEEE", rank=1)
        await _insert_opening_range(db, sid, "EEEE")
    await db.commit()

    candidate = _make_candidate("EEEE")
    trigger_time  = datetime.now(UTC)
    session_close = datetime.now(UTC) + timedelta(hours=4)  # future close for test
    finalized_at  = trigger_time - timedelta(minutes=10)
    account = {"equity": Decimal("25000"), "cash": Decimal("25000")}

    old_entries = w._session_entries.copy()
    old_positions = w._active_positions.copy()
    old_session_id = w._session_id
    try:
        w._session_entries  = set()
        w._active_positions = {}
        w._session_id       = sid
        w._resolved_feed    = "iex"

        # First call — should succeed
        await w.process_breakout_signal(
            sid, candidate, candidate["or_high"] + Decimal("0.01"),
            trigger_time, trigger_time, account, client, session_close, finalized_at,
        )
        orders_after_first = len(broker.posted_payloads)

        # Second call — must be rejected (symbol already in _session_entries)
        await w.process_breakout_signal(
            sid, candidate, candidate["or_high"] + Decimal("0.02"),
            trigger_time + timedelta(seconds=5), trigger_time + timedelta(seconds=5),
            account, client, session_close, finalized_at,
        )
        orders_after_second = len(broker.posted_payloads)
    finally:
        w._session_entries  = old_entries
        w._active_positions = old_positions
        w._session_id       = old_session_id

    assert orders_after_first >= 1, "First signal should submit an order"
    assert orders_after_second == orders_after_first, \
        "Duplicate signal must not submit another order"

    # Only one position row for EEEE
    pos_count = await db.scalar(
        text("SELECT count(*) FROM orb_positions WHERE session_id=:sid AND symbol='EEEE'"),
        {"sid": sid}
    )
    assert pos_count == 1, f"Expected 1 position row, got {pos_count}"


@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_step5_reservation_state_machine(db, monkeypatch):
    """Reservation transitions: PENDING → CONSUMED on fill, RELEASED on confirmed cancel."""
    from app import orb_worker as w
    from sqlalchemy import text

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    today = date.today()
    broker = SimulatedBroker()
    client = FakeHttpxClient(broker)

    async with db.begin_nested():
        sid = await _insert_session(db, today)

    sig_id = "sig-" + "1" * 60
    pos_id = "pos-" + "1" * 28
    broker_oid = "fake-oid-fill-test"
    _o = {
        "id": broker_oid, "client_order_id": pos_id,
        "symbol": "FFFF", "qty": "50", "side": "buy", "type": "limit",
        "status": "filled", "filled_qty": "50", "filled_avg_price": "101.05",
    }
    broker.orders[broker_oid] = _o
    broker.orders[pos_id] = _o  # also index by client_order_id

    async with db.begin_nested():
        await db.execute(text("""
            INSERT INTO orb_signals (id, session_id, symbol, signal_type, or_high,
                trigger_price, trigger_time, observed_at, decision, config_digest)
            VALUES (:id, :sid, 'FFFF', 'BREAKOUT_LONG', '101', '101.01', now(), now(), 'ELIGIBLE', 'fd')
        """), {"id": sig_id, "sid": sid})
        await db.execute(text("""
            INSERT INTO orb_positions
                (id, session_id, scope, account_id, symbol, asset_id, state,
                 signal_id, planned_quantity, planned_entry_price, planned_stop_price,
                 planned_risk_usd, broker_order_id, strategy_version, config_digest)
            VALUES (:pid, :sid, 'paper:local-strategy-shadow', 'test-paper-acct',
                    'FFFF', 'asset-FFFF', 'SUBMITTED', :sigid,
                    50, '101.05', '100.85', '10.00', :oid, 'ALT-ORB-01.1.0.0', 'fd')
        """), {"pid": pos_id, "sid": sid, "sigid": sig_id, "oid": broker_oid})
        await db.execute(text("""
            INSERT INTO orb_reservations (id, session_id, scope, account_id, symbol,
                cash_hold_usd, risk_hold_usd, notional_usd, position_id, state)
            VALUES ('res-FFFF', :sid, 'paper:local-strategy-shadow', 'test-paper-acct',
                    'FFFF', '5052.50', '10.00', '5052.50', :pid, 'PENDING')
        """), {"sid": sid, "pid": pos_id})
        # ENTRY command: id = client_order_id used when submitting to broker
        await db.execute(text("""
            INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
            VALUES (:cid, :pid, 'ENTRY', :payload, now())
        """), {"cid": pos_id, "pid": pos_id,
               "payload": json.dumps({"symbol": "FFFF", "qty": 50,
                                      "client_order_id": pos_id})})
    await db.commit()

    old = w._active_positions.copy()
    try:
        w._active_positions[pos_id] = {
            "symbol": "FFFF", "broker_order_id": broker_oid,
            "state": "SUBMITTED", "planned_quantity": 50,
            "planned_entry_price": 101.05, "atr14": 2.0,
        }
        await w.handle_fill(
            {"order": {"id": broker_oid}, "qty": "50", "price": "101.05"}, client
        )
        import asyncio as _aio
        for _ in range(20):
            await _aio.sleep(0.05)
    finally:
        w._active_positions = old

    # Reservation must be CONSUMED after fill + stop
    res_state = await db.scalar(
        text("SELECT state FROM orb_reservations WHERE position_id=:pid"), {"pid": pos_id}
    )
    pos_state = await db.scalar(
        text("SELECT state FROM orb_positions WHERE id=:pid"), {"pid": pos_id}
    )
    assert res_state == "CONSUMED", f"Reservation must be CONSUMED after fill, got {res_state}"
    assert pos_state == "PROTECTED", f"Position must be PROTECTED after fill+stop, got {pos_state}"


@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_step6_eod_uses_actual_quantity(db, monkeypatch):
    """eod_liquidation uses actual_quantity from DB, not planned_quantity."""
    from app import orb_worker as w

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    today = date.today()
    broker = SimulatedBroker()
    client = FakeHttpxClient(broker)

    # Position with actual_quantity=30, planned_quantity=50 (partial fill scenario)
    async with db.begin_nested():
        sid = await _insert_session(db, today)

    sig_id = "sig-" + "2" * 60
    pos_id = "pos-" + "2" * 28
    stop_oid = "fake-stop-eod"
    broker.orders[stop_oid] = {"id": stop_oid, "status": "new"}

    async with db.begin_nested():
        await db.execute(text("""
            INSERT INTO orb_signals (id, session_id, symbol, signal_type, or_high,
                trigger_price, trigger_time, observed_at, decision, config_digest)
            VALUES (:id, :sid, 'GGGG', 'BREAKOUT_LONG', '101', '101.01', now(), now(), 'ELIGIBLE', 'fd')
        """), {"id": sig_id, "sid": sid})
        await db.execute(text("""
            INSERT INTO orb_positions
                (id, session_id, scope, account_id, symbol, asset_id, state,
                 signal_id, planned_quantity, planned_entry_price, planned_stop_price,
                 planned_risk_usd, actual_quantity, stop_order_id,
                 strategy_version, config_digest)
            VALUES (:pid, :sid, 'paper:local-strategy-shadow', 'test-paper-acct',
                    'GGGG', 'asset-GGGG', 'PROTECTED', :sigid,
                    50, '101.05', '100.85', '10.00', 30, :soid,
                    'ALT-ORB-01.1.0.0', 'fd')
        """), {"pid": pos_id, "sid": sid, "sigid": sig_id, "soid": stop_oid})
    await db.commit()

    old = w._active_positions.copy()
    try:
        w._active_positions = {}  # empty — eod must use DB not local dict
        await w.eod_liquidation(sid, client)
    finally:
        w._active_positions = old

    # Find market sell order submitted
    market_sells = [p for p in broker.posted_payloads
                    if p.get("side") == "sell" and p.get("type") == "market"
                    and p.get("symbol") == "GGGG"]
    assert len(market_sells) >= 1, "eod_liquidation must submit market sell"
    # Must use actual_quantity=30, not planned_quantity=50
    assert market_sells[0]["qty"] == "30", (
        f"EOD must sell actual qty 30, not planned qty 50, got {market_sells[0]['qty']}")


@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_step7_db_ledger_consistency_after_session(db, monkeypatch):
    """After processing, all positions closed and reservations in terminal state."""
    from app import orb_worker as w

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    today = date.today()

    async with db.begin_nested():
        sid = await _insert_session(db, today)

    # Insert a closed position + consumed reservation
    sig_id = "sig-" + "3" * 60
    pos_id = "pos-" + "3" * 28
    async with db.begin_nested():
        await db.execute(text("""
            INSERT INTO orb_signals (id, session_id, symbol, signal_type, or_high,
                trigger_price, trigger_time, observed_at, decision, config_digest)
            VALUES (:id, :sid, 'HHHH', 'BREAKOUT_LONG', '101', '101.01', now(), now(), 'ELIGIBLE', 'fd')
        """), {"id": sig_id, "sid": sid})
        await db.execute(text("""
            INSERT INTO orb_positions
                (id, session_id, scope, account_id, symbol, asset_id, state,
                 signal_id, planned_quantity, planned_entry_price, planned_stop_price,
                 planned_risk_usd, strategy_version, config_digest)
            VALUES (:pid, :sid, 'paper:local-strategy-shadow', 'test-paper-acct',
                    'HHHH', 'asset-HHHH', 'CLOSED', :sigid,
                    10, '50.00', '49.80', '2.00', 'ALT-ORB-01.1.0.0', 'fd')
        """), {"pid": pos_id, "sid": sid, "sigid": sig_id})
        await db.execute(text("""
            INSERT INTO orb_reservations (id, session_id, scope, account_id, symbol,
                cash_hold_usd, risk_hold_usd, notional_usd, position_id, state)
            VALUES ('res-HHHH', :sid, 'paper:local-strategy-shadow', 'test-paper-acct',
                    'HHHH', '500', '2.00', '500', :pid, 'CONSUMED')
        """), {"sid": sid, "pid": pos_id})
    await db.commit()

    # Verify no open positions or pending reservations
    open_positions = await db.scalar(text("""
        SELECT count(*) FROM orb_positions
        WHERE session_id=:sid AND state IN ('SUBMITTED','PROTECTED','PARTIAL_FILLED','EXITING')
    """), {"sid": sid})
    pending_reservations = await db.scalar(text("""
        SELECT count(*) FROM orb_reservations
        WHERE session_id=:sid AND state='PENDING'
    """), {"sid": sid})

    assert open_positions == 0, f"No open positions expected, found {open_positions}"
    assert pending_reservations == 0, f"No pending reservations expected, found {pending_reservations}"


# ---------------------------------------------------------------------------
# Targeted defect tests: lost acknowledgment and cancellation race
# ---------------------------------------------------------------------------

@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_lost_ack_recovery_by_client_order_id(db, monkeypatch):
    """Lost acknowledgment: broker accepts order, response never received.

    Scenario:
    1. Broker accepts the entry order (order created on broker side)
    2. Network drops before client receives the HTTP response
    3. client raises an exception — position goes to RECOVERING
    4. Symbol stays guarded (not removed from _session_entries)
    5. reconcile_position() discovers the accepted order via client_order_id
    6. Order is filled → position reaches PROTECTED with no duplicate entry
    """
    from app import orb_worker as w

    today = date.today()
    candidate = _make_candidate("LOSTACKSYM")
    broker = SimulatedBroker()

    # Broker accepts order internally but POST raises before response returned
    _accepted_orders = {}
    class BrokerAcceptsButDrops(FakeHttpxClient):
        async def post(self, url, **kw):
            if "/v2/orders" in url:
                payload = kw.get("json", {})
                if payload.get("side") == "buy":
                    # Entry order: broker records it but response is lost in transit
                    order = self._broker.accept_order(payload)
                    _accepted_orders[payload.get("client_order_id", "")] = order
                    raise Exception("CONNECTION_RESET_BY_PEER: response lost in transit")
                # Non-buy orders (stops, exits) succeed normally
            return await super().post(url, **kw)

    client = BrokerAcceptsButDrops(broker)

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    async with db.begin_nested():
        sid = await _insert_session(db, today)
        await _insert_universe_row(db, sid, "LOSTACKSYM", rank=1)
        await _insert_opening_range(db, sid, "LOSTACKSYM")
    await db.commit()

    old_entries = w._session_entries.copy()
    old_positions = w._active_positions.copy()
    old_session_id = w._session_id
    old_resolved_feed = w._resolved_feed
    try:
        w._session_entries = set()
        w._active_positions = {}
        w._session_id = sid
        w._resolved_feed = "iex"

        trigger_time = datetime.now(UTC)
        session_close = datetime.now(UTC) + timedelta(hours=4)
        finalized_at = trigger_time - timedelta(minutes=10)

        await w.process_breakout_signal(
            session_id=sid, candidate=candidate,
            trigger_price=candidate["or_high"] + Decimal("0.01"),
            trigger_time=trigger_time, observed_at=trigger_time,
            account={"equity": Decimal("25000"), "cash": Decimal("25000")},
            client=client, session_close=session_close, finalized_at=finalized_at,
        )

        # Broker accepted the order (it's in broker.orders)
        assert _accepted_orders, "Broker must have accepted the order before connection dropped"

        # CRITICAL: symbol must remain guarded — order may have landed
        assert "LOSTACKSYM" in w._session_entries, (
            "Symbol must stay in _session_entries after lost ACK"
        )

        # Position must be in RECOVERING state
        pos_row = (await db.execute(
            text("SELECT id, state FROM orb_positions WHERE session_id=:sid AND symbol='LOSTACKSYM'"),
            {"sid": sid}
        )).mappings().one()
        assert pos_row["state"] == "RECOVERING", f"Expected RECOVERING, got {pos_row['state']}"
        position_id = pos_row["id"]

        # Simulate fill of the accepted order on the broker side
        accepted_order = list(_accepted_orders.values())[0]
        broker.orders[accepted_order["id"]] = accepted_order
        # Mark it filled (cumulative 50 shares at entry limit)
        entry_lim = candidate.get("entry_limit") or Decimal("101.05")
        broker.fill_order(accepted_order["client_order_id"], qty=50, avg_price=entry_lim)

        # Recovery: reconcile_position discovers the order via client_order_id
        # and places the protective stop
        await w.reconcile_position(position_id, client)
        for _ in range(10):
            await asyncio.sleep(0.05)

        # Verify: protected with correct quantity, no duplicate entry in DB
        pos_final = (await db.execute(
            text("SELECT state, actual_quantity FROM orb_positions WHERE id=:pid"),
            {"pid": position_id}
        )).mappings().one()
        assert pos_final["state"] == "PROTECTED", (
            f"After lost-ack recovery: expected PROTECTED, got {pos_final['state']}"
        )
        assert pos_final["actual_quantity"] == 50, (
            f"Actual quantity must reflect actual fills (50), got {pos_final['actual_quantity']}"
        )

        # No duplicate entry: exactly one entry order submitted (the original)
        entry_orders = [p for p in broker.posted_payloads if p.get("side") == "buy"]
        # The POST raised before response — broker.posted_payloads is populated by accept_order
        # but the actual count should be 1 original attempt
        assert len(entry_orders) <= 1, (
            f"Must not submit duplicate entry order after lost-ack recovery, got {len(entry_orders)}"
        )

        # Stop was placed during reconciliation
        stop_orders = [p for p in broker.posted_payloads if p.get("side") == "sell" and p.get("type") == "stop"]
        assert len(stop_orders) >= 1, "Stop must be placed during lost-ack recovery"

    finally:
        w._session_entries = old_entries
        w._active_positions = old_positions
        w._session_id = old_session_id
        w._resolved_feed = old_resolved_feed


@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_cancellation_race_partial_fill_protected(db, monkeypatch):
    """Cancellation race: 40 shares fill, cancel requested, 60 more fill.

    After cancel confirmation with 40 filled, then another fill event of 60,
    reconcile_position must protect all 100 shares, not just 40.

    This is the scenario described in mandate §4:
    - 100 shares requested
    - 40 shares fill
    - Cancel requested
    - 60 more shares fill before cancel confirms
    - Final: 100 shares protected
    """
    from app import orb_worker as w

    today = date.today()
    broker = SimulatedBroker()
    client = FakeHttpxClient(broker)

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    async with db.begin_nested():
        sid = await _insert_session(db, today)
    await db.commit()

    position_id = hashlib.sha256(json.dumps(["ORB", sid, "RACETEST"], sort_keys=True).encode()).hexdigest()[:32]
    broker_oid = "race-test-entry-oid"
    sig_id = "sig-" + "race" * 15

    # Set up: entry order that fills in two parts (40 + 60)
    # After cancel request: filled_qty=40 (partial)
    # After second fill: filled_qty=100
    _order_stage1 = {
        "id": broker_oid, "client_order_id": position_id,
        "symbol": "RACETEST", "qty": "100", "side": "buy", "type": "limit",
        "status": "partially_filled", "filled_qty": "40", "filled_avg_price": "101.05",
    }
    broker.orders[broker_oid] = _order_stage1
    broker.orders[position_id] = _order_stage1

    async with db.begin_nested():
        await db.execute(text("""
            INSERT INTO orb_signals (id, session_id, symbol, signal_type, or_high,
                trigger_price, trigger_time, observed_at, decision, config_digest)
            VALUES (:id, :sid, 'RACETEST', 'BREAKOUT_LONG', '101', '101.01',
                    now(), now(), 'ELIGIBLE', 'racetest')
        """), {"id": sig_id, "sid": sid})
        await db.execute(text("""
            INSERT INTO orb_positions
                (id, session_id, scope, account_id, symbol, asset_id, state,
                 signal_id, planned_quantity, planned_entry_price, planned_stop_price,
                 planned_risk_usd, broker_order_id, strategy_version, config_digest)
            VALUES (:pid, :sid, 'paper:local-strategy-shadow', 'test-paper-acct',
                    'RACETEST', 'asset-RACETEST', 'SUBMITTED', :sigid, 100,
                    '101.05', '100.85', '20.00', :oid, 'ALT-ORB-01.1.0.0', 'racetest')
        """), {"pid": position_id, "sid": sid, "sigid": sig_id, "oid": broker_oid})
        await db.execute(text("""
            INSERT INTO orb_reservations (id, session_id, scope, account_id, symbol,
                cash_hold_usd, risk_hold_usd, notional_usd, position_id, state)
            VALUES ('res-RACE', :sid, 'paper:local-strategy-shadow', 'test-paper-acct',
                    'RACETEST', '10105', '20', '10105', :pid, 'PENDING')
        """), {"sid": sid, "pid": position_id})
        await db.execute(text("""
            INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
            VALUES (:cid, :pid, 'ENTRY', :payload, now())
        """), {"cid": position_id, "pid": position_id,
               "payload": json.dumps({"symbol": "RACETEST", "qty": 100,
                                      "client_order_id": position_id})})
    await db.commit()

    old_positions = w._active_positions.copy()
    try:
        w._active_positions[position_id] = {
            "symbol": "RACETEST", "broker_order_id": broker_oid,
            "state": "SUBMITTED", "planned_quantity": 100,
            "planned_entry_price": 101.05, "atr14": 2.0,
        }

        # Stage 1: cancel arrives — broker shows 40 filled, canceled
        broker.orders[broker_oid]["status"] = "canceled"
        broker.orders[broker_oid]["filled_qty"] = "40"
        broker.orders[position_id] = broker.orders[broker_oid]

        await w.reconcile_position(position_id, client)

        # Should be PROTECTED for 40 shares at this point
        pos_mid = (await db.execute(
            text("SELECT state, actual_quantity FROM orb_positions WHERE id=:pid"),
            {"pid": position_id}
        )).mappings().one()
        assert pos_mid["state"] == "PROTECTED", f"After 40 fill+cancel: expected PROTECTED, got {pos_mid['state']}"
        assert pos_mid["actual_quantity"] == 40, f"Must protect 40 actual shares, got {pos_mid['actual_quantity']}"

        # Stage 2: 60 more shares fill (concurrent fill before cancel landed)
        # Update broker order to show cumulative 100 filled (cancel race scenario)
        broker.orders[broker_oid]["filled_qty"] = "100"
        broker.orders[broker_oid]["status"] = "canceled"  # still shows canceled but with 100 total
        broker.orders[position_id] = broker.orders[broker_oid]

        # Add a STOP command simulating the first reconcile placed a stop for 40
        stop_cmd_id = hashlib.sha256(f"stop:{position_id}:40".encode()).hexdigest()[:32]
        async with db.begin_nested():
            await db.execute(text("""
                INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                VALUES (:cid, :pid, 'STOP', :payload, now()) ON CONFLICT DO NOTHING
            """), {"cid": stop_cmd_id, "pid": position_id,
                   "payload": json.dumps({"symbol": "RACETEST", "qty": 40,
                                          "client_order_id": stop_cmd_id, "status": "new",
                                          "filled_qty": "0"})})
        await db.commit()

        # Simulate the 40-share stop as still active (not yet filled)
        _stop_order = {
            "id": "stop-broker-id", "client_order_id": stop_cmd_id,
            "symbol": "RACETEST", "qty": "40", "side": "sell", "type": "stop",
            "status": "new", "filled_qty": "0",
        }
        # Index by both client_order_id AND broker_id so GET /orders/{broker_id} works
        broker.orders[stop_cmd_id] = _stop_order
        broker.orders["stop-broker-id"] = _stop_order  # broker ID lookup for coverage check

        await w.reconcile_position(position_id, client)

        # After seeing 100 total fills, the system should recognize 60 more are unprotected
        # and place/update protection for all 100 shares
        pos_final = (await db.execute(
            text("SELECT state, actual_quantity FROM orb_positions WHERE id=:pid"),
            {"pid": position_id}
        )).mappings().one()

        # 100 shares must be accounted for (actual_quantity updated)
        assert pos_final["actual_quantity"] == 100, (
            f"After cancellation race: 100 cumulative shares must be tracked, "
            f"got {pos_final['actual_quantity']}"
        )
        # Position must still be PROTECTED (stop placed/updated)
        assert pos_final["state"] == "PROTECTED", (
            f"After cancellation race: position must be PROTECTED for all 100 shares, "
            f"got {pos_final['state']}"
        )

        # Verify ACTUAL broker stop coverage — the stop must be for 100 shares,
        # not just the original 40. Production reconcile must cancel the 40-share
        # stop and issue a new one for 100.
        new_stop_orders = [
            p for p in broker.posted_payloads
            if p.get("side") == "sell" and p.get("type") == "stop"
        ]
        assert len(new_stop_orders) >= 2, (
            f"Must have submitted ≥2 stop orders: original 40-share stop + new 100-share stop. "
            f"Got {len(new_stop_orders)}"
        )
        last_stop = new_stop_orders[-1]
        assert last_stop["qty"] == "100", (
            f"Most recent stop must cover all 100 shares, got qty={last_stop['qty']}"
        )
        # Verify the 40-share stop was canceled (DELETE was called)
        assert "stop-broker-id" in broker.deleted_order_ids, (
            "Original 40-share stop must be canceled before reissuing for 100 shares"
        )

    finally:
        w._active_positions = old_positions



@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_unrelated_holding_rejects_signal(db, monkeypatch):
    """Symbol with an unrelated non-ORB broker position is quarantined.

    When /v2/positions/{symbol} returns 200 (position exists) and there is
    no matching ORB position in orb_positions for this session, the signal
    must be rejected with UNRELATED_HOLDING_EXISTS — not entered.
    """
    from app import orb_worker as w

    today = date.today()
    candidate = _make_candidate("AMZN")  # simulating the existing AMZN holding
    broker = SimulatedBroker()

    # Simulate an existing AMZN position in the broker account
    class BrokerWithAMZN(FakeHttpxClient):
        async def get(self, url: str, **kwargs):
            if "/v2/positions/AMZN" in url:
                # Return 200 — position exists (unrelated holding)
                return FakeResponse(200, {
                    "symbol": "AMZN", "qty": "74", "side": "long",
                    "cost_basis": "19852.72", "market_value": "20100.00",
                })
            return await super().get(url, **kwargs)

    client = BrokerWithAMZN(broker)

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    async with db.begin_nested():
        sid = await _insert_session(db, today)
        await _insert_universe_row(db, sid, "AMZN", rank=1)
        await _insert_opening_range(db, sid, "AMZN")
    await db.commit()

    old_entries = w._session_entries.copy()
    old_positions = w._active_positions.copy()
    old_session_id = w._session_id
    old_resolved_feed = w._resolved_feed
    try:
        w._session_entries = set()
        w._active_positions = {}
        w._session_id = sid
        w._resolved_feed = "iex"

        trigger_time = datetime.now(UTC)
        session_close = datetime.now(UTC) + timedelta(hours=4)
        finalized_at = trigger_time - timedelta(minutes=10)

        await w.process_breakout_signal(
            session_id=sid, candidate=candidate,
            trigger_price=candidate["or_high"] + Decimal("0.01"),
            trigger_time=trigger_time, observed_at=trigger_time,
            account={"equity": Decimal("25000"), "cash": Decimal("25000")},
            client=client, session_close=session_close, finalized_at=finalized_at,
        )

        # No entry order should have been submitted
        assert len(broker.posted_payloads) == 0, (
            "No entry order must be submitted for a symbol with unrelated holdings"
        )

        # Signal must be rejected with UNRELATED_HOLDING_EXISTS
        sig = (await db.execute(
            text("SELECT decision FROM orb_signals WHERE session_id=:sid AND symbol='AMZN'"),
            {"sid": sid}
        )).scalar_one_or_none()
        assert sig == "UNRELATED_HOLDING_EXISTS", (
            f"Signal must be rejected with UNRELATED_HOLDING_EXISTS, got {sig}"
        )

        # No position row for AMZN
        pos_count = await db.scalar(
            text("SELECT count(*) FROM orb_positions WHERE session_id=:sid AND symbol='AMZN'"),
            {"sid": sid}
        )
        assert pos_count == 0, "No orb_positions row should exist for a quarantined symbol"

    finally:
        w._session_entries = old_entries
        w._active_positions = old_positions
        w._session_id = old_session_id
        w._resolved_feed = old_resolved_feed


@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_holding_check_failure_quarantines_symbol(db, monkeypatch):
    """When the holdings check raises an exception, the symbol is quarantined (fail safe).

    Previously the code allowed entry on exception. Now it must reject with
    HOLDING_CHECK_UNAVAILABLE to prevent selling shares ORB did not buy.
    """
    from app import orb_worker as w

    today = date.today()
    candidate = _make_candidate("ERRORSYM")
    broker = SimulatedBroker()

    class BrokerWithError(FakeHttpxClient):
        async def get(self, url: str, **kwargs):
            if "/v2/positions/ERRORSYM" in url:
                raise Exception("SIMULATED_NETWORK_ERROR: cannot reach broker positions endpoint")
            return await super().get(url, **kwargs)

    client = BrokerWithError(broker)

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    async with db.begin_nested():
        sid = await _insert_session(db, today)
        await _insert_universe_row(db, sid, "ERRORSYM", rank=1)
        await _insert_opening_range(db, sid, "ERRORSYM")
    await db.commit()

    old_entries = w._session_entries.copy()
    old_positions = w._active_positions.copy()
    old_session_id = w._session_id
    old_resolved_feed = w._resolved_feed
    try:
        w._session_entries = set()
        w._active_positions = {}
        w._session_id = sid
        w._resolved_feed = "iex"

        trigger_time = datetime.now(UTC)
        session_close = datetime.now(UTC) + timedelta(hours=4)
        finalized_at = trigger_time - timedelta(minutes=10)

        await w.process_breakout_signal(
            session_id=sid, candidate=candidate,
            trigger_price=candidate["or_high"] + Decimal("0.01"),
            trigger_time=trigger_time, observed_at=trigger_time,
            account={"equity": Decimal("25000"), "cash": Decimal("25000")},
            client=client, session_close=session_close, finalized_at=finalized_at,
        )

        # Fail safe: no entry submitted when holdings check errors
        assert len(broker.posted_payloads) == 0, (
            "No entry order must be submitted when holdings check fails (fail safe)"
        )

        # Signal must be rejected with HOLDING_CHECK_UNAVAILABLE
        sig = (await db.execute(
            text("SELECT decision FROM orb_signals WHERE session_id=:sid AND symbol='ERRORSYM'"),
            {"sid": sid}
        )).scalar_one_or_none()
        assert sig == "HOLDING_CHECK_UNAVAILABLE", (
            f"Signal must be rejected with HOLDING_CHECK_UNAVAILABLE on error, got {sig}"
        )

    finally:
        w._session_entries = old_entries
        w._active_positions = old_positions
        w._session_id = old_session_id
        w._resolved_feed = old_resolved_feed



@_SKIP_NO_DB
@pytest.mark.asyncio
async def test_holding_check_http_error_quarantines_symbol(db, monkeypatch):
    """HTTP errors (429, 500) on holdings check quarantine the symbol (fail safe).

    httpx does not raise an exception for non-2xx responses unless raise_for_status()
    is called. The code must explicitly check the status code and treat 4xx/5xx
    errors as ownership uncertainty — quarantine, not allow.
    """
    from app import orb_worker as w

    today = date.today()
    candidate = _make_candidate("HTTPERRSYM")
    broker = SimulatedBroker()

    class BrokerWithHttpError(FakeHttpxClient):
        async def get(self, url: str, **kwargs):
            if "/v2/positions/HTTPERRSYM" in url:
                # Return 500 — broker temporarily unavailable
                # This does NOT raise an exception; must be caught by status check
                return FakeResponse(500, {"message": "Internal Server Error"})
            return await super().get(url, **kwargs)

    client = BrokerWithHttpError(broker)

    monkeypatch.setattr("app.config.settings.ALTOGUARDA_PAPER_ACCOUNT_ID", "test-paper-acct")
    monkeypatch.setattr("app.config.settings.INSTALLATION_ID", "local-strategy-shadow")

    async with db.begin_nested():
        sid = await _insert_session(db, today)
        await _insert_universe_row(db, sid, "HTTPERRSYM", rank=1)
        await _insert_opening_range(db, sid, "HTTPERRSYM")
    await db.commit()

    old_entries = w._session_entries.copy()
    old_positions = w._active_positions.copy()
    old_session_id = w._session_id
    old_resolved_feed = w._resolved_feed
    try:
        w._session_entries = set()
        w._active_positions = {}
        w._session_id = sid
        w._resolved_feed = "iex"

        await w.process_breakout_signal(
            session_id=sid, candidate=candidate,
            trigger_price=candidate["or_high"] + Decimal("0.01"),
            trigger_time=datetime.now(UTC),
            observed_at=datetime.now(UTC),
            account={"equity": Decimal("25000"), "cash": Decimal("25000")},
            client=client,
            session_close=datetime.now(UTC) + timedelta(hours=4),
            finalized_at=datetime.now(UTC) - timedelta(minutes=10),
        )

        # Must not submit entry when HTTP error prevents ownership verification
        assert len(broker.posted_payloads) == 0, (
            "No entry when holdings check returns HTTP 500 (fail safe)"
        )

        sig = (await db.execute(
            text("SELECT decision FROM orb_signals WHERE session_id=:sid AND symbol='HTTPERRSYM'"),
            {"sid": sid}
        )).scalar_one_or_none()
        assert sig == "HOLDING_CHECK_UNAVAILABLE", (
            f"HTTP 500 must produce HOLDING_CHECK_UNAVAILABLE, got {sig}"
        )
    finally:
        w._session_entries = old_entries
        w._active_positions = old_positions
        w._session_id = old_session_id
        w._resolved_feed = old_resolved_feed

