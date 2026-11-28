"""Behavioral tests for the shadow intelligence consumer.

Verifies:
- Disabled mode returns fallback with no intelligence
- Shadow mode computes counterfactual without modifying baseline
- Expired/synthetic intelligence is rejected
- Baseline decision is preserved identically in all modes
"""
import pytest
from app.services.intelligence_consumer import IntelligenceConsumer, _is_operational


# ── _is_operational ───────────────────────────────────────────────────────────

def test_operational_rejects_incomplete():
    assert not _is_operational({"status": "INSUFFICIENT_DATA", "context": {"source_type": "PAPER_ACTUAL"}})


def test_operational_rejects_fixture():
    assert not _is_operational({"status": "COMPLETE", "context": {"source_type": "SYNTHETIC_FIXTURE"}})


def test_operational_rejects_expired():
    assert not _is_operational({
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2020-01-01T00:00:00+00:00",
    })


def test_operational_accepts_valid():
    assert _is_operational({
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00",
    })


# ── IntelligenceConsumer.shadow_evaluate ──────────────────────────────────────

def _consumer(mode="shadow"):
    return IntelligenceConsumer(
        base_url="http://localhost:8090",
        api_token="test-token",
        mode=mode,
        installation_id="test",
    )


def test_shadow_evaluate_no_intelligence_returns_fallback():
    consumer = _consumer("shadow")
    baseline = {"allocations": {"AAPL": 100, "NVDA": 50}}
    result = consumer.shadow_evaluate(
        baseline_decision=baseline,
        candidate_snapshot_id="snap-001",
        ranking_record=None,
        session_date="2026-01-01",
        config_digest="test-digest",
    )
    assert result["consumption_result"] == "FALLBACK"
    assert result["baseline_decision"] == baseline
    assert result["shadow_decision"] == baseline


def test_shadow_evaluate_does_not_modify_baseline_qty():
    """Shadow evaluation MUST NOT change the actual quantities in baseline_decision."""
    consumer = _consumer("shadow")
    baseline = {"allocations": {"AAPL": 100, "NVDA": 50}}
    ranking = {
        "intelligence_id": "intel-001",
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
    result = consumer.shadow_evaluate(
        baseline_decision=baseline,
        candidate_snapshot_id="snap-001",
        ranking_record=ranking,
        session_date="2026-01-01",
        config_digest="test-digest",
    )
    assert result["consumption_result"] == "SHADOW_ONLY"
    # Actual quantities MUST remain unchanged
    for symbol, alloc in result["shadow_decision"]["allocations"].items():
        assert alloc["shadow_qty"] == alloc["baseline_qty"], (
            f"Shadow must not change actual qty for {symbol}: "
            f"baseline={alloc['baseline_qty']} shadow_qty={alloc['shadow_qty']}"
        )
    # Original baseline_decision dict is unchanged
    assert baseline == {"allocations": {"AAPL": 100, "NVDA": 50}}


def test_disabled_consumer_shadow_evaluate_returns_fallback():
    consumer = _consumer("disabled")
    baseline = {"allocations": {"AAPL": 100}}
    result = consumer.shadow_evaluate(
        baseline_decision=baseline,
        candidate_snapshot_id="snap-001",
        ranking_record=None,
        session_date="2026-01-01",
        config_digest="test-digest",
    )
    assert result["consumption_result"] == "FALLBACK"
    assert result["baseline_decision"] == baseline


def test_active_mode_rejected():
    with pytest.raises(ValueError, match="active"):
        IntelligenceConsumer(
            base_url="http://localhost:8090",
            api_token="",
            mode="active",
        )


def test_shadow_baseline_equivalence():
    """Disabled and shadow both return identical actual trading decisions."""
    baseline = {"allocations": {"AAPL": 100, "NVDA": 50, "TSLA": 25}}
    disabled = _consumer("disabled")
    shadow = _consumer("shadow")

    r_disabled = disabled.shadow_evaluate(baseline, "snap-x", None, "2026-01-01", "digest")
    r_shadow = shadow.shadow_evaluate(baseline, "snap-x", None, "2026-01-01", "digest")

    # Both should produce identical actual baseline decisions
    assert r_disabled["baseline_decision"] == baseline
    assert r_shadow["baseline_decision"] == baseline
    # Neither modifies the original
    assert baseline == {"allocations": {"AAPL": 100, "NVDA": 50, "TSLA": 25}}
