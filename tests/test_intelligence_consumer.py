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


# ── IntelligenceConsumer.get_candidate_tiers ──────────────────────────────────

def _consumer(mode="shadow"):
    return IntelligenceConsumer(
        base_url="http://localhost:8090",
        api_token="test-token",
        mode=mode,
        installation_id="test",
    )


def _ranking(*symbols_and_ranks):
    """Build a valid ranking record. symbols_and_ranks: list of (symbol, rank) tuples."""
    return {
        "intelligence_id": "intel-001",
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00",
        "typed_output": {
            "candidate_snapshot_id": "snap-001",
            "completeness": "COMPLETE",
            "rankings": [
                {"symbol": s, "contextual_rank": r}
                for s, r in symbols_and_ranks
            ],
        },
    }


def test_get_tiers_no_intelligence_all_unranked():
    """No ranking → all candidates are 'unranked' (fail-open)."""
    consumer = _consumer("shadow")
    tiers = consumer.get_candidate_tiers(
        [{"symbol": "AAPL"}, {"symbol": "NVDA"}], ranking_record=None
    )
    assert tiers == {"AAPL": "unranked", "NVDA": "unranked"}


def test_get_tiers_valid_ranking_classifies():
    """Valid ranking classifies top-half approved, bottom-half doubtful."""
    consumer = _consumer("shadow")
    ranking = _ranking(("AAPL", 1), ("NVDA", 2))
    tiers = consumer.get_candidate_tiers(
        [{"symbol": "AAPL"}, {"symbol": "NVDA"}], ranking, threshold=0.5
    )
    assert tiers["AAPL"] == "approved"
    assert tiers["NVDA"] == "doubtful"


def test_get_tiers_disabled_always_unranked():
    """Disabled mode → all 'unranked' regardless of ranking content."""
    consumer = _consumer("disabled")
    ranking = _ranking(("AAPL", 1), ("NVDA", 2))
    tiers = consumer.get_candidate_tiers(
        [{"symbol": "AAPL"}, {"symbol": "NVDA"}], ranking
    )
    assert all(t == "unranked" for t in tiers.values())


def test_active_mode_rejected():
    with pytest.raises(ValueError, match="active"):
        IntelligenceConsumer(
            base_url="http://localhost:8090",
            api_token="",
            mode="active",
        )


def test_shadow_baseline_equivalence():
    """Disabled and shadow both classify candidates — but gate is only active in active_paper."""
    disabled = _consumer("disabled")
    shadow = _consumer("shadow")
    active = _consumer("active_paper")
    ranking = _ranking(("AAPL", 1), ("NVDA", 2), ("TSLA", 3))
    candidates = [{"symbol": "AAPL"}, {"symbol": "NVDA"}, {"symbol": "TSLA"}]

    tiers_disabled = disabled.get_candidate_tiers(candidates, ranking)
    tiers_shadow   = shadow.get_candidate_tiers(candidates, ranking)
    tiers_active   = active.get_candidate_tiers(candidates, ranking)

    # Disabled: all unranked (not evaluated)
    assert all(t == "unranked" for t in tiers_disabled.values())
    # Shadow: classified but gate_active=False → all candidates still proceed
    assert not shadow.gate_active
    # Active: classified and gate_active=True → doubtful candidates excluded
    assert active.gate_active
    # Tier classifications are identical for shadow and active_paper
    assert tiers_shadow == tiers_active


# ── fetch_candidate_ranking: deterministic is the decision of record ──────────

def _rank_rec(rid: str, model_id: str, snap: str = "snap-1") -> dict:
    return {
        "intelligence_id": rid,
        "model_id": model_id,
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00",
        "typed_output": {"candidate_snapshot_id": snap, "rankings": []},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("items,expected", [
    # agent record listed first must NOT win over the deterministic ranking
    ([_rank_rec("agent", "hermes-agent"), _rank_rec("det", "deterministic")], "det"),
    # agent-only → no ranking used for gating (advisory)
    ([_rank_rec("agent", "hermes-agent")], None),
    # missing model_id is not treated as deterministic
    ([_rank_rec("anon", "")], None),
])
async def test_deterministic_ranking_is_decision_of_record(items, expected):
    from unittest.mock import AsyncMock

    from app.services import intelligence_consumer as ic

    ic._cache.clear()
    consumer = IntelligenceConsumer("http://agi", "tok", mode="active_paper")
    consumer._get = AsyncMock(return_value={"items": items})  # type: ignore[method-assign]
    got = await consumer.fetch_candidate_ranking("snap-1")
    assert (got or {}).get("intelligence_id") == expected
    ic._cache.clear()


# ── fetch_market_regime: only the deterministic regime sizes positions ────────

def _regime_rec(rid: str, model_id: str, direction: str, supersedes: str | None = None) -> dict:
    return {
        "intelligence_id": rid,
        "model_id": model_id,
        "supersedes_id": supersedes,
        "status": "COMPLETE",
        "context": {"source_type": "PUBLIC_OBSERVATION"},
        "valid_until": "2099-01-01T00:00:00+00:00",
        "typed_output": {"direction": direction},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("items,expected", [
    # newest record is an agent regime that superseded the deterministic one → ignored
    ([_regime_rec("agent", "hermes-agent", "BEARISH", supersedes="det"),
      _regime_rec("det", "deterministic", "BULLISH")], "BULLISH"),
    # agent-only → no regime (fail-open to unscaled size)
    ([_regime_rec("agent", "hermes-agent", "BEARISH")], None),
    # missing model_id is not deterministic
    ([_regime_rec("anon", "", "BEARISH")], None),
    # deterministic opening regime supersedes the deterministic premarket regime
    ([_regime_rec("open", "deterministic", "NEUTRAL", supersedes="pre"),
      _regime_rec("pre", "deterministic", "BULLISH")], "NEUTRAL"),
    # a deterministic record superseded by a newer deterministic one is never used,
    # even when it is listed first
    ([_regime_rec("pre", "deterministic", "BULLISH"),
      _regime_rec("open", "deterministic", "BEARISH", supersedes="pre")], "BEARISH"),
])
async def test_market_regime_requires_deterministic_model_id(items, expected):
    from unittest.mock import AsyncMock

    consumer = IntelligenceConsumer("http://agi", "tok", mode="active_paper")
    consumer._get = AsyncMock(return_value={"items": items})  # type: ignore[method-assign]
    got = await consumer.fetch_market_regime()
    assert (got or {}).get("direction") == expected
    params = consumer._get.await_args.args[1]
    assert params["typed_output_type"] == "MarketRegimeAssessment"
    assert params["exclude_superseded"] == "false" and params["limit"] == 20
