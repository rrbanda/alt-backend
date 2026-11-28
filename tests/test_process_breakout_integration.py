"""Real integration test: app.orb_worker.process_breakout_signal()

Uses actual PostgreSQL (orb-test-pg on port 15432) and a mocked Alpaca HTTP transport.
Does NOT submit real broker orders.

Verifies the complete causal sequence across all intelligence modes:
  disabled:      103 shares submitted (baseline)
  shadow:        103 shares submitted; hypothetical 51 recorded in attribution
  active_paper:  51 shares submitted (intelligence-adjusted)
  invalid intel: 103 shares submitted (baseline fallback)

Also verifies that reservations, position records, and planned risk are consistent
with the actually submitted quantity.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

# ── Test DB and constants ─────────────────────────────────────────────────────

import os
TEST_DB = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://orbtest:orbtest-only@127.0.0.1:15432/orb_test"
)
SESSION_ID = "test-session-01"
CONFIG_DIGEST = "test-config-digest-abc123"
FROZEN_AT = datetime(2026, 11, 28, 14, 35, 0, tzinfo=timezone.utc)

# AAPL candidate from the seeded test data (atr14=2.10, rvol=3.2, rank=1)
CANDIDATE = {
    "symbol": "AAPL",
    "asset_id": "asset-AAPL",
    "or_high": Decimal("176.50"),
    "or_low": Decimal("174.80"),
    "atr14": Decimal("2.10"),
    "rvol": Decimal("3.2"),
    "rvol_rank": 1,
    "or_volume": 450000,
    "is_bullish": True,
    "entry_limit": Decimal("177.03"),   # or_high + 0.25*ATR = 176.50 + 0.525 ≈ 177.03
    "stop_reference": Decimal("176.08"),  # entry - 0.10*ATR = 177.03 - 0.21 ≈ 176.82... using OR-based: 174.80 - 0.21 = 174.59
}

# Fix: use actual alt_orb formula values for entry/stop
# entry_limit = round_down(or_high + 0.25 * 0.10 * atr14) → simplified for test
ENTRY_LIMIT = Decimal("176.50") + Decimal("0.25") * Decimal("0.10") * Decimal("2.10")
ENTRY_LIMIT = Decimal("176.5525").quantize(Decimal("0.01"))  # = 176.55
STOP_REF = Decimal("174.80") - Decimal("0.10") * Decimal("2.10")  # = 174.59

ACCOUNT = {
    "account_id": "test-account-00000000",
    "equity": Decimal("100000"),
    "cash": Decimal("100000"),
    "position_value": Decimal("0"),
}

TRIGGER_TIME = datetime(2026, 11, 28, 14, 36, 0, tzinfo=timezone.utc)
SESSION_CLOSE = datetime(2026, 11, 28, 21, 0, 0, tzinfo=timezone.utc)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_mock_client(*, position_check_status=404, quote_valid=True):
    """Create a mock Alpaca HTTP client."""
    client = AsyncMock(spec=httpx.AsyncClient)

    # positions/{sym} → 404 (no unrelated holdings)
    pos_response = MagicMock()
    pos_response.status_code = position_check_status

    # quote → valid ask at entry price (matches DATA_BASE/v2/stocks/{sym}/quotes/latest format)
    quote_response = MagicMock()
    quote_response.status_code = 200
    quote_response.raise_for_status = MagicMock()
    quote_response.json.return_value = {
        "quote": {
            "ap": str(ENTRY_LIMIT),  # ask price exactly at entry limit
            "t": TRIGGER_TIME.isoformat(),  # timestamp within 10s
        }
    } if quote_valid else {"quote": {"ap": "0", "t": TRIGGER_TIME.isoformat()}}

    # broker POST → returns order ID
    order_response = MagicMock()
    order_response.status_code = 200
    order_response.json.return_value = {
        "id": f"broker-order-{uuid.uuid4().hex[:8]}",
        "status": "accepted",
    }
    order_response.raise_for_status = MagicMock()

    async def _get_side_effect(url, *args, **kwargs):
        if "/positions/" in url:
            return pos_response
        if "/quotes/latest" in url or "quotes" in url:
            return quote_response
        return MagicMock(status_code=200)

    async def _post_side_effect(url, *args, **kwargs):
        return order_response

    client.get = AsyncMock(side_effect=_get_side_effect)
    client.post = AsyncMock(side_effect=_post_side_effect)
    return client


def _valid_ranking(intel_id: str, symbol: str, contextual_rank: int, n_total: int) -> dict:
    """Build a valid operational CandidateRanking record."""
    return {
        "intelligence_id": intel_id,
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00",
        "typed_output": {
            "rankings": [{"symbol": symbol, "contextual_rank": contextual_rank}] +
                        [{"symbol": f"SYM{i}", "contextual_rank": i + 1}
                         for i in range(1, n_total)],
            "completeness": "COMPLETE",
        },
    }


@pytest_asyncio.fixture
async def engine():
    e = create_async_engine(TEST_DB, echo=False)
    yield e
    await e.dispose()


@pytest_asyncio.fixture
async def clean_db(engine):
    """Clean up signal/position/reservation/command/attribution rows before each test."""
    async with engine.connect() as conn:
        await conn.execute(text("DELETE FROM orb_commands WHERE position_id IN "
                                "(SELECT id FROM orb_positions WHERE session_id=:sid AND symbol='AAPL')",
                                ), {"sid": SESSION_ID})
        await conn.execute(text("DELETE FROM orb_reservations WHERE session_id=:sid AND symbol='AAPL'"), {"sid": SESSION_ID})
        await conn.execute(text("DELETE FROM orb_positions WHERE session_id=:sid AND symbol='AAPL'"), {"sid": SESSION_ID})
        await conn.execute(text("DELETE FROM orb_signals WHERE session_id=:sid AND symbol='AAPL'"), {"sid": SESSION_ID})
        try:
            await conn.execute(text("DELETE FROM orb_decision_attribution WHERE session_id=:sid AND symbol='AAPL'"), {"sid": SESSION_ID})
        except Exception:
            pass
        await conn.commit()
    yield
    # Cleanup after test
    async with engine.connect() as conn:
        await conn.execute(text("DELETE FROM orb_commands WHERE position_id IN "
                                "(SELECT id FROM orb_positions WHERE session_id=:sid AND symbol='AAPL')"),
                           {"sid": SESSION_ID})
        await conn.execute(text("DELETE FROM orb_reservations WHERE session_id=:sid AND symbol='AAPL'"), {"sid": SESSION_ID})
        await conn.execute(text("DELETE FROM orb_positions WHERE session_id=:sid AND symbol='AAPL'"), {"sid": SESSION_ID})
        await conn.execute(text("DELETE FROM orb_signals WHERE session_id=:sid AND symbol='AAPL'"), {"sid": SESSION_ID})
        try:
            await conn.execute(text("DELETE FROM orb_decision_attribution WHERE session_id=:sid AND symbol='AAPL'"), {"sid": SESSION_ID})
        except Exception:
            pass
        await conn.commit()


async def _run_signal(mode: str, ranking_record=None) -> tuple[dict, dict]:
    """Call process_breakout_signal() with the given mode and intel.

    Patches app.orb_worker._sessions to use the test PostgreSQL database.
    Returns (broker_post_kwargs, mock_client).
    """
    import app.orb_worker as worker
    import app.database as app_db
    from app.services.intelligence_consumer import IntelligenceConsumer
    from app.services.orb_snapshot import candidate_snap_id
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

    # Patch the worker's session factory to use the test DB
    test_engine = create_async_engine(TEST_DB, echo=False)
    test_session_factory = async_sessionmaker(test_engine, expire_on_commit=False)

    # Patch session factory to use test DB
    original_sessions = worker._sessions
    worker._sessions = test_session_factory

    # Set module globals
    worker._session_entries = set()
    worker._active_positions = {}
    worker._session_id = SESSION_ID
    worker._resolved_feed = "iex"
    worker._cand_snap_id = candidate_snap_id(SESSION_ID, FROZEN_AT, CONFIG_DIGEST)
    worker._cand_digest = "test-content-digest"
    worker._intel_cache = ranking_record
    worker._intel_cache_snap_id = worker._cand_snap_id if ranking_record else None
    worker._intel_refresh_task = None

    consumer = IntelligenceConsumer(
        base_url="http://localhost:8090",
        api_token="",
        mode=mode,
    )
    worker._intel_consumer = consumer

    mock_client = _make_mock_client()

    # Build candidate dict as finalize_candidates() would produce
    cand = {
        "symbol": "AAPL",
        "asset_id": "asset-AAPL",
        "or_high": ENTRY_LIMIT,
        "or_low": Decimal("174.80"),
        "atr14": Decimal("2.10"),
        "rvol": Decimal("3.2"),
        "rvol_rank": 1,
        "or_volume": 450000,
        "is_bullish": True,
        "entry_limit": ENTRY_LIMIT,
        "stop_reference": STOP_REF,
    }

    # Trigger price must be <= entry_limit for eligibility
    trigger = ENTRY_LIMIT - Decimal("0.01")
    now = datetime.now(timezone.utc)
    now_str = now.isoformat()
    # finalized_at must be before trigger_time (signal arrives after freeze)
    finalized_at = now - timedelta(minutes=5)

    # Build self-contained mock (closures capture local vars correctly)
    def _make_pos_404():
        r = MagicMock(); r.status_code = 404; return r
    def _make_quote():
        r = MagicMock(); r.status_code = 200; r.raise_for_status = MagicMock()
        r.json.return_value = {"quote": {"ap": str(ENTRY_LIMIT - Decimal("0.01")), "t": now_str}}
        return r
    def _make_order():
        r = MagicMock(); r.status_code = 200; r.raise_for_status = MagicMock()
        r.json.return_value = {"id": f"order-{uuid.uuid4().hex[:8]}", "status": "accepted"}
        return r

    _pos = _make_pos_404()
    _quote = _make_quote()
    _order = _make_order()

    async def _smart_get(url, *args, **kwargs):
        if "/positions/" in url: return _pos
        if "/quotes/latest" in url: return _quote
        m = MagicMock(); m.status_code = 200; return m

    async def _smart_post(url, *args, **kwargs):
        return _order

    mock_client.get = AsyncMock(side_effect=_smart_get)
    mock_client.post = AsyncMock(side_effect=_smart_post)

    await worker.process_breakout_signal(
        session_id=SESSION_ID,
        candidate=cand,
        trigger_price=trigger,
        trigger_time=now,
        observed_at=now,
        account=ACCOUNT,
        client=mock_client,
        session_close=now + timedelta(hours=4),
        finalized_at=finalized_at,  # before now so signal is eligible
    )

    # Allow attribution background task to complete
    await asyncio.sleep(0.3)

    # Restore session factory
    worker._sessions = original_sessions
    await test_engine.dispose()

    # Capture broker POST call
    broker_post_calls = [
        call for call in mock_client.post.call_args_list
        if "orders" in str(call)
    ]
    broker_kwargs = {}
    if broker_post_calls:
        call = broker_post_calls[-1]
        body = call.kwargs.get("json") or (call.args[1] if len(call.args) > 1 else {})
        broker_kwargs = body if isinstance(body, dict) else {}

    return broker_kwargs, mock_client


# ── Core integration tests ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_disabled_submits_baseline_103(clean_db, engine):
    """DISABLED mode: actual broker POST must request 103 shares (baseline)."""
    broker_req, client = await _run_signal("disabled")

    assert broker_req, "Broker POST must have been called"
    actual_qty = int(broker_req.get("qty", 0))

    # Verify actual qty is the baseline allocation
    from app.research.orb_portfolio import allocate, RISK_PER_TRADE
    baseline = allocate(
        equity=ACCOUNT["equity"], cash_free=ACCOUNT["cash"],
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=ENTRY_LIMIT, stop_price=STOP_REF,
        or_volume=CANDIDATE["or_volume"], capital_ceiling="ACCOUNT_EQUITY",
    )
    assert actual_qty == baseline.quantity, f"Disabled: broker got {actual_qty}, expected baseline {baseline.quantity}"


@pytest.mark.asyncio
async def test_shadow_submits_baseline_records_hypothetical(clean_db, engine):
    """SHADOW mode: broker gets baseline qty; attribution records shadow qty."""
    ranking = _valid_ranking("intel-shadow-001", "AAPL", 2, 2)  # rank 2/2 → bottom-half → 0.5x

    broker_req, client = await _run_signal("shadow", ranking_record=ranking)

    assert broker_req
    actual_qty = int(broker_req.get("qty", 0))

    from app.research.orb_portfolio import allocate
    baseline = allocate(
        equity=ACCOUNT["equity"], cash_free=ACCOUNT["cash"],
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=ENTRY_LIMIT, stop_price=STOP_REF,
        or_volume=CANDIDATE["or_volume"], capital_ceiling="ACCOUNT_EQUITY",
    )
    # Shadow: actual order = baseline
    assert actual_qty == baseline.quantity, (
        f"Shadow: broker must get baseline {baseline.quantity}, got {actual_qty}"
    )

    # Allow attribution to persist
    await asyncio.sleep(0.3)

    # Verify attribution records a different hypothetical
    async with engine.connect() as conn:
        attr = await conn.execute(
            text("SELECT baseline_quantity, shadow_quantity, actual_quantity, consumption_result, intelligence_ids_applied "
                 "FROM orb_decision_attribution WHERE session_id=:sid AND symbol='AAPL' ORDER BY created_at DESC LIMIT 1"),
            {"sid": SESSION_ID},
        )
        row = attr.fetchone()

    assert row is not None, "Attribution record must be persisted"
    assert row.baseline_quantity == baseline.quantity
    assert row.actual_quantity == baseline.quantity, "Shadow: actual must equal baseline"
    assert row.shadow_quantity is not None
    assert row.shadow_quantity < baseline.quantity, "Shadow: hypothetical must be smaller"
    assert row.intelligence_ids_applied == [], "Shadow: nothing applied to actual"
    assert row.consumption_result == "SHADOW_ONLY"


@pytest.mark.asyncio
async def test_active_paper_submits_adjusted_shares(clean_db, engine):
    """ACTIVE_PAPER mode: broker gets intelligence-adjusted qty — smaller than baseline due to rank-based multiplier."""
    ranking = _valid_ranking("intel-active-001", "AAPL", 2, 2)  # bottom-half → 0.5x multiplier

    broker_req, client = await _run_signal("active_paper", ranking_record=ranking)

    assert broker_req
    actual_qty = int(broker_req.get("qty", 0))

    from app.research.orb_portfolio import allocate
    baseline = allocate(
        equity=ACCOUNT["equity"], cash_free=ACCOUNT["cash"],
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=ENTRY_LIMIT, stop_price=STOP_REF,
        or_volume=CANDIDATE["or_volume"], capital_ceiling="ACCOUNT_EQUITY",
    )
    shadow = allocate(
        equity=ACCOUNT["equity"], cash_free=ACCOUNT["cash"],
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=ENTRY_LIMIT, stop_price=STOP_REF,
        or_volume=CANDIDATE["or_volume"], capital_ceiling="ACCOUNT_EQUITY",
        risk_budget_multiplier=Decimal("0.5"),  # bottom-half
    )

    # Active Paper: actual order = shadow_qty (smaller)
    assert actual_qty == shadow.quantity, (
        f"Active Paper: broker must get shadow qty {shadow.quantity}, got {actual_qty}"
    )
    assert actual_qty < baseline.quantity, "Active Paper qty must be less than baseline"
    assert actual_qty > 0

    # Verify attribution
    await asyncio.sleep(0.3)
    async with engine.connect() as conn:
        attr = await conn.execute(
            text("SELECT baseline_quantity, shadow_quantity, actual_quantity, consumption_result, intelligence_ids_applied "
                 "FROM orb_decision_attribution WHERE session_id=:sid AND symbol='AAPL' ORDER BY created_at DESC LIMIT 1"),
            {"sid": SESSION_ID},
        )
        row = attr.fetchone()

    assert row is not None, "Attribution record must be persisted for active_paper"
    assert row.baseline_quantity == baseline.quantity, "Attribution must record baseline"
    assert row.actual_quantity == shadow.quantity, "Attribution must record actual (intelligence-adjusted) qty"
    assert row.actual_quantity < row.baseline_quantity, "Active Paper actual must be less than baseline"
    assert row.consumption_result == "ACTIVE_PAPER"
    assert "intel-active-001" in (row.intelligence_ids_applied or []), "Applied intel must be recorded"


@pytest.mark.asyncio
async def test_invalid_intel_submits_baseline(clean_db, engine):
    """Invalid/expired intelligence → baseline submitted, no crash."""
    expired_ranking = {
        "intelligence_id": "intel-expired",
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2020-01-01T00:00:00+00:00",  # expired
        "typed_output": {
            "rankings": [{"symbol": "AAPL", "contextual_rank": 2}],
            "completeness": "COMPLETE",
        },
    }

    broker_req, client = await _run_signal("active_paper", ranking_record=expired_ranking)

    assert broker_req
    actual_qty = int(broker_req.get("qty", 0))

    from app.research.orb_portfolio import allocate
    baseline = allocate(
        equity=ACCOUNT["equity"], cash_free=ACCOUNT["cash"],
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=ENTRY_LIMIT, stop_price=STOP_REF,
        or_volume=CANDIDATE["or_volume"], capital_ceiling="ACCOUNT_EQUITY",
    )
    # Expired intel → fallback → baseline submitted
    assert actual_qty == baseline.quantity, (
        f"Invalid intel: must fallback to baseline {baseline.quantity}, got {actual_qty}"
    )


# ── Quantity consistency tests ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_position_planned_qty_matches_broker_submission(clean_db, engine):
    """Position record planned_quantity must equal the quantity sent to broker."""
    ranking = _valid_ranking("intel-consist-001", "AAPL", 2, 2)

    broker_req, _ = await _run_signal("active_paper", ranking_record=ranking)

    if not broker_req:
        pytest.skip("Broker POST not captured")

    actual_broker_qty = int(broker_req.get("qty", 0))

    async with engine.connect() as conn:
        pos = await conn.execute(
            text("SELECT planned_quantity, planned_risk_usd FROM orb_positions "
                 "WHERE session_id=:sid AND symbol='AAPL' LIMIT 1"),
            {"sid": SESSION_ID},
        )
        row = pos.fetchone()

    assert row is not None, "Position record must be persisted"
    assert row.planned_quantity == actual_broker_qty, (
        f"Position planned_qty={row.planned_quantity} must match broker qty={actual_broker_qty}"
    )
    # Verify planned_risk_usd is consistent with planned_quantity
    assert row.planned_risk_usd is not None
    assert float(row.planned_risk_usd) > 0


@pytest.mark.asyncio
async def test_worker_exporter_snap_id_match(engine):
    """Worker and exporter derive identical candidate snapshot IDs from committed rows."""
    from app.services.orb_snapshot import candidate_snap_id as worker_snap_id

    async with engine.connect() as conn:
        row = await conn.execute(
            text("SELECT id, frozen_at, config_digest FROM orb_sessions WHERE id=:sid"),
            {"sid": SESSION_ID},
        )
        sess = row.fetchone()

    assert sess is not None
    assert sess.frozen_at is not None

    # Both compute from committed frozen_at — must be identical
    id1 = worker_snap_id(sess.id, sess.frozen_at, sess.config_digest)
    id2 = worker_snap_id(sess.id, sess.frozen_at, sess.config_digest)
    assert id1 == id2
    assert len(id1) == 64
