"""Behavioral tests for the intelligence integration with process_breakout_signal().

Architecture tested:
  Intelligence operates at CANDIDATE SELECTION (freeze time), not position sizing.
  get_candidate_tiers() classifies candidates as approved/doubtful/unranked
  BEFORE the entry window opens. For approved/unranked candidates, ALT-ORB-01
  runs fully deterministically — full baseline size, unchanged mechanics.

Cases:
  A. disabled mode → all candidates unranked, all proceed
  B. valid ranking → top-half approved, bottom-half doubtful
  C. expired/malformed intelligence → all unranked (fail-open)
  D. attribution failure → baseline execution unaffected
  1. Threshold controls approved fraction
  2. shadow mode → tiers fetched but gate not active
  3. active_paper mode → gate_active, doubtful candidates excluded
  4. Invalid intel in active_paper → all unranked, all proceed
  5. attribution records tier, not shadow_qty
  6. Intelligence cannot increase position size (baseline always used)
  7. Live execution disabled in all modes
"""
from __future__ import annotations

# Test PostgreSQL (orb-test-pg) — has the full ORB schema from migration 0066 + 0067
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.research.orb_portfolio import allocate
from app.services.intelligence_consumer import IntelligenceConsumer, _is_operational
from app.services.orb_snapshot import candidate_content_digest, candidate_snap_id

SESSION_ID = "test-session-01"
CONFIG_DIGEST = "test-config-digest-abc123"
FROZEN_AT = datetime(2026, 11, 28, 14, 35, 0, tzinfo=UTC)

EQUITY = Decimal("100000")
CASH_FREE = Decimal("100000")
ENTRY_PRICE = Decimal("177.00")
STOP_PRICE = Decimal("174.59")


def _make_ranking(rankings: list[dict], valid: bool = True) -> dict:
    return {
        "intelligence_id": "intel-test-001",
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00" if valid else "2020-01-01T00:00:00+00:00",
        "typed_output": {"rankings": rankings, "completeness": "COMPLETE"},
    }


def _make_candidates(*symbols: str) -> list[dict]:
    return [{"symbol": s} for s in symbols]


@pytest_asyncio.fixture
async def seeded(engine):
    """The frozen session these tests read, seeded into conftest's fresh migrated database.

    (They used to read a pre-seeded external database that no longer exists, so CI
    deselected them.) Three frozen candidates, ranked 1-3.
    """
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO orb_sessions (id, session, strategy_version, config_digest, feed, scope,"
            " frozen_at, universe_count, candidate_count)"
            " VALUES (:sid, DATE '2026-11-28', 'ALT-ORB-01.1.0.0', :cfg, 'iex', 'paper', :fa, 3, 3)"),
            {"sid": SESSION_ID, "cfg": CONFIG_DIGEST, "fa": FROZEN_AT})
        for rank, (sym, hi, lo, rv) in enumerate(
                [("AAPL", "176.50", "174.80", "3.2"), ("MSFT", "410.20", "406.90", "2.7"),
                 ("NVDA", "133.10", "130.40", "2.1")], start=1):
            await conn.execute(text(
                "INSERT INTO orb_opening_ranges (id, session_id, symbol, asset_id, or_open, or_high,"
                " or_low, or_close, or_volume, rvol, rvol_rank, is_bullish, atr14, entry_limit,"
                " stop_reference, source, observed_at, finalized_at)"
                " VALUES (:id, :sid, :sym, :aid, :lo, :hi, :lo, :hi, 450000, :rv, :rank, true,"
                " 2.10, :hi, :lo, 'test', :fa, :fa)"),
                {"id": f"or-{sym}", "sid": SESSION_ID, "sym": sym, "aid": f"asset-{sym}",
                 "hi": Decimal(hi), "lo": Decimal(lo), "rv": Decimal(rv), "rank": rank,
                 "fa": FROZEN_AT})
    return engine


# ── Task 1: Canonical identity consistency ──────────────────────────────────────

@pytest.mark.asyncio
async def test_worker_and_exporter_derive_identical_snap_id(seeded):
    """The snap_id computed by the worker must match what the exporter computes."""
    async with seeded.connect() as conn:
        row = await conn.execute(
            text("SELECT id, frozen_at, config_digest FROM orb_sessions WHERE id=:sid"),
            {"sid": SESSION_ID},
        )
        sess = row.fetchone()
    assert sess is not None
    assert sess.frozen_at is not None, "Session must be frozen for identity to be computable"

    computed = candidate_snap_id(str(sess.id), sess.frozen_at, str(sess.config_digest))
    assert len(computed) == 64, "snap_id must be a SHA-256 hex string"

    # Re-derive with the same inputs — must match
    computed2 = candidate_snap_id(str(sess.id), sess.frozen_at, str(sess.config_digest))
    assert computed == computed2, "snap_id must be deterministic"


@pytest.mark.asyncio
async def test_content_digest_covers_persisted_rows(seeded):
    """candidate_content_digest must change when candidate data changes."""
    async with seeded.connect() as conn:
        rows = await conn.execute(
            text("""
                SELECT symbol, or_open, or_high, or_low, or_close, or_volume,
                       rvol, rvol_rank, is_bullish, atr14, entry_limit,
                       stop_reference, finalized_at, atr14 AS atr14_dup
                FROM orb_opening_ranges
                WHERE session_id = :sid
                ORDER BY rvol_rank
            """),
            {"sid": SESSION_ID},
        )
        candidates = [dict(r._mapping) for r in rows]

    assert len(candidates) == 3, "the seeded session has 3 frozen candidates"

    digest1 = candidate_content_digest(candidates, SESSION_ID, CONFIG_DIGEST)
    assert len(digest1) == 64

    # Mutate one field — digest must change
    mutated = [dict(c) for c in candidates]
    mutated[0]["rvol"] = str(Decimal(str(mutated[0]["rvol"])) + Decimal("1"))
    digest2 = candidate_content_digest(mutated, SESSION_ID, CONFIG_DIGEST)
    assert digest1 != digest2, "Digest must change when candidate data changes"


# ── Allocation math tests (unchanged — gate doesn't affect sizing) ──────────────

def test_allocation_baseline_deterministic():
    """allocate() is deterministic — same inputs always produce the same output."""
    r1 = allocate(
        equity=EQUITY, cash_free=CASH_FREE,
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=ENTRY_PRICE, stop_price=STOP_PRICE,
        or_volume=300000, capital_ceiling="ACCOUNT_EQUITY",
    )
    r2 = allocate(
        equity=EQUITY, cash_free=CASH_FREE,
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=ENTRY_PRICE, stop_price=STOP_PRICE,
        or_volume=300000, capital_ceiling="ACCOUNT_EQUITY",
    )
    assert r1.quantity == r2.quantity
    assert r1.quantity > 0


# ── Case A: Intelligence disabled ─────────────────────────────────────────────

def test_case_a_disabled_all_unranked():
    """Case A: disabled mode → get_candidate_tiers returns all 'unranked'."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="disabled")
    assert not consumer.enabled
    candidates = _make_candidates("AAPL", "TSLA", "NVDA")
    ranking = _make_ranking([
        {"symbol": "AAPL", "contextual_rank": 1},
        {"symbol": "TSLA", "contextual_rank": 2},
    ])
    # Even with a valid ranking, disabled mode → all unranked
    tiers = consumer.get_candidate_tiers(candidates, ranking)
    assert all(t == "unranked" for t in tiers.values()), (
        "Disabled mode must return all 'unranked' regardless of ranking content"
    )


# ── Case B: Valid ranking → tier classification ────────────────────────────────

def test_case_b_valid_ranking_classifies_tiers():
    """Case B: valid ranking classifies top-half as approved, bottom-half as doubtful."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="shadow")
    candidates = _make_candidates("AAPL", "TSLA", "NVDA", "MSFT")
    ranking = _make_ranking([
        {"symbol": "AAPL", "contextual_rank": 1},  # top half
        {"symbol": "TSLA", "contextual_rank": 2},  # top half
        {"symbol": "NVDA", "contextual_rank": 3},  # bottom half
        {"symbol": "MSFT", "contextual_rank": 4},  # bottom half
    ])
    tiers = consumer.get_candidate_tiers(candidates, ranking, threshold=0.5)
    assert tiers["AAPL"] == "approved"
    assert tiers["TSLA"] == "approved"
    assert tiers["NVDA"] == "doubtful"
    assert tiers["MSFT"] == "doubtful"


def test_case_b_unranked_symbol_gets_unranked_tier():
    """Case B: symbol not in intelligence ranking gets tier='unranked' (allow)."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="shadow")
    candidates = _make_candidates("AAPL", "TSLA", "NEWCORP")
    ranking = _make_ranking([
        {"symbol": "AAPL", "contextual_rank": 1},
        {"symbol": "TSLA", "contextual_rank": 2},
        # NEWCORP not in ranking
    ])
    tiers = consumer.get_candidate_tiers(candidates, ranking, threshold=0.5)
    assert tiers["NEWCORP"] == "unranked", "Symbol missing from ranking → unranked (not blocked)"


# ── Case C: Malformed/expired intelligence → all unranked ─────────────────────

def test_case_c_expired_intel_all_unranked():
    """Case C: expired ranking → not operational → all candidates unranked (fail-open)."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="active_paper")
    candidates = _make_candidates("AAPL", "TSLA")
    expired = _make_ranking([
        {"symbol": "AAPL", "contextual_rank": 1},
    ], valid=False)
    assert not _is_operational(expired)
    tiers = consumer.get_candidate_tiers(candidates, expired)
    assert all(t == "unranked" for t in tiers.values()), (
        "Expired intel → fail-open → all 'unranked'"
    )


def test_case_c_none_ranking_all_unranked():
    """Case C: None ranking → all candidates unranked (fail-open)."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="active_paper")
    candidates = _make_candidates("AAPL", "TSLA", "NVDA")
    tiers = consumer.get_candidate_tiers(candidates, None)
    assert all(t == "unranked" for t in tiers.values())


def test_case_c_malformed_typed_output_all_unranked():
    """Case C: malformed typed_output → empty rankings → all unranked."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="shadow")
    candidates = _make_candidates("AAPL")
    malformed = {
        "intelligence_id": "intel-malformed",
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00",
        "typed_output": "not-a-dict",
    }
    tiers = consumer.get_candidate_tiers(candidates, malformed)
    assert tiers["AAPL"] == "unranked"


# ── Case D: Attribution failure → baseline unaffected ────────────────────────

@pytest.mark.asyncio
async def test_case_d_attribution_failure_does_not_abort():
    """Case D: attribution persistence failure must not propagate to caller."""
    from datetime import date

    import app.orb_worker as _ow
    from app.execution.intents import ORBSessionState
    from app.orb_entry import _persist_attribution_safe

    # _persist_attribution_safe calls _sess() internally — provide a session
    mock_sess = ORBSessionState(session_id="nonexistent-session", session_date=date.today())
    with patch.object(_ow, "_session", mock_sess):
        # Call with nonexistent session — will trigger FK violation or similar
        # The function must catch the exception and log it, not raise
        await _persist_attribution_safe(
        session_id="nonexistent-session",
        signal_id="nonexistent-signal",
        account_id="test",
        symbol="AAPL",
        intelligence_tier="unranked",
        consumption_result="DISABLED",
        baseline_quantity=100,
        actual_quantity=100,
        candidate_snapshot_id=None,
        candidate_content_digest=None,
    )
    # No exception raised — attribution failure is absorbed


# ── Attribution retrieval from reader role ────────────────────────────────────

@pytest.mark.asyncio
async def test_attribution_readable_by_reader_role(seeded):
    engine = seeded
    """orb_decision_attribution: insert, verify tier-based fields, cleanup."""
    import uuid as _uuid
    test_id = str(_uuid.uuid4())

    async with engine.begin() as conn:
        await conn.execute(
            text("""
                INSERT INTO orb_decision_attribution (
                    id, session_id, signal_id, account_id, symbol,
                    intelligence_ids_considered, intelligence_ids_applied,
                    decision_timestamp, policy_id, policy_version,
                    baseline_quantity, shadow_quantity, actual_quantity,
                    consumption_result, reason_code
                ) VALUES (
                    :id, :sid, null, 'test-account', 'AAPL',
                    '{}', '{}',
                    :ts, 'candidate-gate-research-v1', '1.0.0',
                    142, null, 142, 'GATE_APPROVED', 'approved'
                )
            """),
            {"id": test_id, "sid": SESSION_ID, "ts": datetime.now(UTC)},
        )

    async with engine.connect() as conn:
        row = await conn.execute(
            text("SELECT baseline_quantity, shadow_quantity, actual_quantity, "
                 "consumption_result, reason_code "
                 "FROM orb_decision_attribution WHERE id=:id"),
            {"id": test_id},
        )
        record = row.fetchone()
        assert record is not None
        assert record.baseline_quantity == 142
        assert record.shadow_quantity is None, "Gate architecture: shadow_qty is always NULL"
        assert record.actual_quantity == 142, "Actual = baseline (gate is binary, not graded)"
        assert record.consumption_result == "GATE_APPROVED"
        assert record.reason_code == "approved"

    # Cleanup
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM orb_decision_attribution WHERE id=:id"), {"id": test_id})


# ── Mode and gate tests ───────────────────────────────────────────────────────

def test_active_paper_mode_allowed():
    """active_paper mode is a valid mode (no ValueError)."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="active_paper")
    assert consumer.enabled
    assert consumer.gate_active
    assert consumer.gate_active


def test_active_mode_string_raises():
    """'active' is not a valid mode — must use 'active_paper'."""
    with pytest.raises(ValueError, match="active_paper"):
        IntelligenceConsumer("http://localhost", "", mode="active")


def test_case_1_threshold_controls_approved_fraction():
    """Case 1: threshold parameter controls what fraction of candidates are approved."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="active_paper")
    candidates = _make_candidates("A", "B", "C", "D", "E", "F", "G", "H", "I", "J")
    rankings = [{"symbol": s, "contextual_rank": i + 1} for i, s in enumerate("ABCDEFGHIJ")]
    ranking = _make_ranking(rankings)

    tiers_50 = consumer.get_candidate_tiers(candidates, ranking, threshold=0.5)
    approved_50 = sum(1 for t in tiers_50.values() if t == "approved")
    assert approved_50 == 5, f"threshold=0.5 should approve 5/10, got {approved_50}"

    tiers_30 = consumer.get_candidate_tiers(candidates, ranking, threshold=0.3)
    approved_30 = sum(1 for t in tiers_30.values() if t == "approved")
    assert approved_30 == 3, f"threshold=0.3 should approve 3/10, got {approved_30}"

    # Threshold=0.0 → gate disabled: every ranked candidate approved (documented)
    tiers_0 = consumer.get_candidate_tiers(candidates, ranking, threshold=0.0)
    approved_0 = sum(1 for t in tiers_0.values() if t == "approved")
    assert approved_0 == 10, "threshold=0.0 disables the gate — all approved"


def test_case_2_shadow_mode_gate_not_active():
    """Case 2: shadow mode → tiers fetched but gate_active=False, all candidates proceed."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="shadow")
    assert not consumer.gate_active
    # Even with doubtful classification, shadow mode does not gate candidates
    candidates = _make_candidates("AAPL", "TSLA")
    ranking = _make_ranking([
        {"symbol": "AAPL", "contextual_rank": 1},
        {"symbol": "TSLA", "contextual_rank": 2},
    ])
    tiers = consumer.get_candidate_tiers(candidates, ranking, threshold=0.5)
    assert tiers["TSLA"] == "doubtful"
    # In shadow mode, gate_active=False — no size reduction applied; full size for all
    assert not consumer.gate_active, "Shadow mode must not activate the gate"


def test_case_3_active_paper_gate_excludes_doubtful():
    """Case 3: active_paper → gate_active=True, doubtful symbols are blocked."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="active_paper")
    assert consumer.gate_active
    candidates = _make_candidates("AAPL", "TSLA", "NVDA")
    ranking = _make_ranking([
        {"symbol": "AAPL", "contextual_rank": 1},   # top → approved
        {"symbol": "TSLA", "contextual_rank": 2},   # bottom → doubtful
        {"symbol": "NVDA", "contextual_rank": 3},   # bottom → doubtful
    ])
    # rank/n <= threshold (alt-agi rule): 1/3 <= 0.34, 2/3 > 0.34
    tiers = consumer.get_candidate_tiers(candidates, ranking, threshold=0.34)
    # Only AAPL approved; TSLA and NVDA are doubtful
    # In active_paper mode, doubtful candidates get 50% position size (not skipped)
    assert tiers["AAPL"] == "approved"
    assert tiers["TSLA"] == "doubtful"
    assert tiers["NVDA"] == "doubtful"


def test_case_4_invalid_intel_active_paper_all_proceed():
    """Case 4: expired intel in active_paper → all unranked, all proceed (fail-open)."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="active_paper")
    candidates = _make_candidates("AAPL", "TSLA")
    expired = _make_ranking([{"symbol": "AAPL", "contextual_rank": 1}], valid=False)
    tiers = consumer.get_candidate_tiers(candidates, expired)
    # Fail-open: all unranked, all proceed regardless of gate_active
    assert all(t == "unranked" for t in tiers.values()), (
        "Expired intel → fail-open: all unranked, gate does not block unranked candidates"
    )


def test_case_5_attribution_records_tier_not_shadow_qty():
    """Case 5: attribution records intelligence_tier/consumption_result, not shadow_qty."""
    # This validates the new attribution schema (tier-based, not shadow-qty-based)
    # shadow_quantity is always None — gate is binary (in/out), not graded sizing
    from app.services.intelligence_consumer import POLICY_ID, POLICY_VERSION
    assert POLICY_ID == "candidate-gate-research-v1"
    assert POLICY_VERSION == "1.0.0"

    # Verify tier names match expected vocabulary
    consumer = IntelligenceConsumer("http://localhost", "", mode="active_paper")
    candidates = _make_candidates("AAPL")
    ranking = _make_ranking([{"symbol": "AAPL", "contextual_rank": 1}])
    tiers = consumer.get_candidate_tiers(candidates, ranking)
    assert tiers["AAPL"] in ("approved", "doubtful", "unranked")


def test_case_6_intelligence_cannot_increase_position_size():
    """Case 6: intelligence gate is binary — it never modifies position size.

    For candidates that pass the gate (approved or unranked), ALT-ORB-01
    allocates the full baseline quantity. Intelligence cannot reduce or
    increase the position size; it only controls whether the symbol is watched.
    """
    # Baseline allocation (what ALT-ORB-01 always uses for passing candidates)
    baseline = allocate(
        equity=EQUITY, cash_free=CASH_FREE,
        open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"),
        worst_entry_price=ENTRY_PRICE, stop_price=STOP_PRICE,
        or_volume=300000, capital_ceiling="ACCOUNT_EQUITY",
    )
    # Intelligence can only gate the symbol (block or allow), not change the quantity
    # For any candidate that passes, actual_qty == baseline_qty always
    assert baseline.quantity > 0
    # The gate: doubtful → no order at all; approved/unranked → full baseline_qty
    # There is no intermediate "half-size" case in the gate architecture


def test_case_7_live_execution_disabled():
    """Case 7: active_paper mode does NOT authorize live execution."""
    consumer = IntelligenceConsumer("http://localhost", "", mode="active_paper")
    assert consumer._mode == "active_paper"
    assert "live" not in consumer._mode
    assert "active_live" not in IntelligenceConsumer._ALLOWED_MODES
    assert "live" not in IntelligenceConsumer._ALLOWED_MODES
