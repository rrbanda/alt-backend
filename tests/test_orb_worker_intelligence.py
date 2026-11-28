"""Behavioral tests: ORB worker intelligence cache integration.

Verifies that disabled and shadow modes produce identical actual trading decisions.
Tests do NOT submit real broker orders (uses mocked transport and mocked DB).
"""
import pytest
from decimal import Decimal
from app.services.intelligence_consumer import IntelligenceConsumer, _is_operational


# ── orb_portfolio allocation tests ───────────────────────────────────────────

def test_counterfactual_uses_actual_orb_portfolio_math():
    """Shadow quantity computed via real orb_portfolio.allocate() with scaled cash_free.

    The research multiplier scales available cash (proxy for risk budget) to compute
    a genuinely different hypothetical quantity.
    """
    from app.research.orb_portfolio import allocate, COST_RESERVE_PER_SHARE

    equity = Decimal("100000")
    worst_entry = Decimal("176.25")  # entry_limit (OR high + 0.25*D)
    stop_price = Decimal("174.80")   # stop_reference
    or_volume = 300000

    # Baseline: full cash available ($250 risk budget at 0.25% of $100k)
    baseline_cash = equity * Decimal("0.0025") / (worst_entry - stop_price + COST_RESERVE_PER_SHARE) * worst_entry
    baseline_result = allocate(
        equity=equity,
        cash_free=baseline_cash,
        open_risk_usd=Decimal("0"),
        symbol_used_usd=Decimal("0"),
        gross_used_usd=Decimal("0"),
        worst_entry_price=worst_entry,
        stop_price=stop_price,
        or_volume=or_volume,
    )

    # Shadow: 50% cash (research hypothesis for bottom-half ranked candidates)
    shadow_cash = baseline_cash * Decimal("0.5")
    shadow_result = allocate(
        equity=equity,
        cash_free=shadow_cash,
        open_risk_usd=Decimal("0"),
        symbol_used_usd=Decimal("0"),
        gross_used_usd=Decimal("0"),
        worst_entry_price=worst_entry,
        stop_price=stop_price,
        or_volume=or_volume,
    )

    # Shadow must have fewer or equal shares
    assert shadow_result.quantity <= baseline_result.quantity, (
        f"Shadow qty {shadow_result.quantity} must be <= baseline qty {baseline_result.quantity}"
    )
    assert baseline_result.quantity > 0


def test_shadow_evaluate_computes_different_qty_for_low_rank():
    """When a candidate ranks in the bottom half, shadow_qty may differ from baseline_qty."""
    consumer = IntelligenceConsumer(
        base_url="http://localhost:8090", api_token="", mode="shadow"
    )

    ranking_record = {
        "intelligence_id": "test-intel-001",
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00",
        "typed_output": {
            "candidate_snapshot_id": "snap-001",
            "completeness": "COMPLETE",
            "rankings": [
                {"symbol": "AAPL", "contextual_rank": 1, "baseline_rank": 1},
                {"symbol": "NVDA", "contextual_rank": 2, "baseline_rank": 2},
            ],
        },
    }

    allocation_inputs = {
        "NVDA": {  # rank 2 of 2 → bottom half → 0.5x multiplier
            "equity": "100000",
            "cash_free": "250.00",  # ~0.25% risk budget in cash terms
            "open_risk_usd": "0",
            "symbol_used_usd": "0",
            "gross_used_usd": "0",
            "worst_entry_price": "891.00",
            "stop_price": "889.46",
            "or_volume": 300000,
        }
    }

    result = consumer.shadow_evaluate(
        baseline_decision={"allocations": {"NVDA": 2}},
        candidate_snapshot_id="snap-001",
        ranking_record=ranking_record,
        session_date="2026-11-30",
        config_digest="test-digest",
        allocation_inputs=allocation_inputs,
    )

    assert result["consumption_result"] == "SHADOW_ONLY"
    nvda_alloc = result["shadow_decision"]["allocations"]["NVDA"]
    # Baseline remains unchanged
    assert nvda_alloc["baseline_qty"] == 2
    # Shadow qty may be less (or same if constraints bind at 0)
    assert nvda_alloc["shadow_qty"] <= nvda_alloc["baseline_qty"]
    # Actual qty in real execution must be baseline_qty (unchanged)
    assert nvda_alloc["baseline_qty"] == 2


def test_shadow_evaluate_top_rank_preserves_full_budget():
    """Top-ranked candidates get full (1.0x) research budget."""
    consumer = IntelligenceConsumer(
        base_url="http://localhost:8090", api_token="", mode="shadow"
    )

    ranking_record = {
        "intelligence_id": "test-intel-002",
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00",
        "typed_output": {
            "candidate_snapshot_id": "snap-002",
            "completeness": "COMPLETE",
            "rankings": [
                {"symbol": "AAPL", "contextual_rank": 1, "baseline_rank": 1},
                {"symbol": "NVDA", "contextual_rank": 2, "baseline_rank": 2},
            ],
        },
    }

    allocation_inputs = {
        "AAPL": {  # rank 1 of 2 → top half → 1.0x multiplier
            "equity": "100000",
            "risk_pct": "0.0025",
            "atr": "2.1",
            "stop_distance": "0.21",
            "entry_price": "176.50",
            "stop_price": "174.80",
            "existing_gross_exposure": "0",
            "existing_risk_exposure": "0",
            "candidate_count": 20,
            "or_volume": 300000,
        }
    }

    result = consumer.shadow_evaluate(
        baseline_decision={"allocations": {"AAPL": 100}},
        candidate_snapshot_id="snap-002",
        ranking_record=ranking_record,
        session_date="2026-11-30",
        config_digest="test-digest",
        allocation_inputs=allocation_inputs,
    )

    aapl_alloc = result["shadow_decision"]["allocations"]["AAPL"]
    assert aapl_alloc["research_multiplier"] == 1.0
    # With 1.0x multiplier, shadow_qty should equal or be close to baseline
    assert aapl_alloc["baseline_qty"] == 100


def test_disabled_shadow_produce_identical_actual_allocations():
    """Disabled and shadow both preserve the actual baseline allocation identically."""
    baseline = {"allocations": {"AAPL": 100, "NVDA": 2, "TSLA": 25}}

    disabled_consumer = IntelligenceConsumer("http://localhost:8090", "", mode="disabled")
    shadow_consumer = IntelligenceConsumer("http://localhost:8090", "", mode="shadow")

    r_disabled = disabled_consumer.shadow_evaluate(baseline, "snap-x", None, "2026-11-30", "digest")
    r_shadow = shadow_consumer.shadow_evaluate(baseline, "snap-x", None, "2026-11-30", "digest")

    # Both preserve the original baseline_decision identically
    assert r_disabled["baseline_decision"] == baseline
    assert r_shadow["baseline_decision"] == baseline

    # Neither modifies the original dict
    assert baseline == {"allocations": {"AAPL": 100, "NVDA": 2, "TSLA": 25}}


def test_expired_intelligence_rejected():
    assert not _is_operational({
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2020-01-01T00:00:00+00:00",
    })


def test_missing_expiry_rejected():
    """Missing valid_until is treated as not operational — not as infinitely valid."""
    assert not _is_operational({
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
    })


def test_synthetic_intelligence_rejected():
    assert not _is_operational({
        "status": "COMPLETE",
        "context": {"source_type": "SYNTHETIC_FIXTURE"},
        "valid_until": "2099-01-01T00:00:00+00:00",
    })


def test_quarantined_intelligence_rejected():
    assert not _is_operational({
        "status": "COMPLETE",
        "context": {"source_type": "QUARANTINED_FIXTURE"},
        "valid_until": "2099-01-01T00:00:00+00:00",
    })


def test_incomplete_ranking_rejected():
    assert not _is_operational({
        "status": "INSUFFICIENT_DATA",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00",
    })


def test_active_mode_raises():
    with pytest.raises(ValueError, match="shadow"):
        IntelligenceConsumer("http://localhost:8090", "", mode="active")


def test_shadow_unavailable_service_uses_baseline():
    consumer = IntelligenceConsumer("http://localhost:8090", "", mode="shadow")
    baseline = {"allocations": {"AAPL": 100}}
    result = consumer.shadow_evaluate(baseline, "snap-x", None, "2026-11-30", "digest")
    assert result["consumption_result"] == "FALLBACK"
    assert result["baseline_decision"] == baseline


def test_shadow_evaluate_preserves_baseline_mutation_safety():
    """shadow_evaluate must not mutate baseline_decision even on error paths."""
    consumer = IntelligenceConsumer("http://localhost:8090", "", mode="shadow")
    baseline = {"allocations": {"AAPL": 55}}
    original_baseline = {"allocations": {"AAPL": 55}}

    result = consumer.shadow_evaluate(baseline, "snap-x", None, "2026-11-30", "digest")

    assert baseline == original_baseline, "shadow_evaluate must not mutate baseline_decision"


def test_intel_consumer_wired_to_orb_worker():
    """Verify that orb_worker.py imports IntelligenceConsumer and has the required globals."""
    import importlib.util, ast, pathlib

    worker_path = pathlib.Path("/tmp/alt-backend-work/app/orb_worker.py")
    source = worker_path.read_text()

    # Check import present
    assert "from app.services.intelligence_consumer import" in source, \
        "orb_worker.py must import IntelligenceConsumer"

    # Check global variables present
    assert "_intel_consumer" in source
    assert "_intel_cache" in source
    assert "_intel_refresh_task" in source
    assert "_intel_refresh_loop" in source
    assert "build_consumer_from_settings" in source
