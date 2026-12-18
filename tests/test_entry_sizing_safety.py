"""Intelligence sizing safety — post-allocation modifiers may only REDUCE risk.

Covers compute_entry_size (orb_entry), gate threshold parsing and the tier rule
(intelligence_consumer), regime factor mapping and the intraday regime refresh
(orb_or_collection). Every case asserts exact quantities.
"""

from __future__ import annotations

import itertools
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.execution.intents import ORBSessionState
from app.orb_entry import compute_entry_size
from app.orb_or_collection import _fetch_intel_tiers_at_freeze, _refresh_market_regime
from app.services.intelligence_consumer import (
    IntelligenceConsumer,
    regime_size_factors,
    resolve_gate_threshold,
)

# Base allocation used throughout: 100 shares, $1.70/share stop distance.
BASE_QTY = 100
PER_SHARE = Decimal("1.70")
BASE_RISK = PER_SHARE * BASE_QTY  # 170.00
BUDGET = Decimal("250")  # 0.25% of $100k


def _size(**kw):
    args = dict(
        base_qty=BASE_QTY,
        base_planned_risk=BASE_RISK,
        risk_budget=BUDGET,
        gate_active=True,
        intel_tier="unranked",
        spy_below_sma200=False,
        vix_stress=False,
        agi_direction_multiplier=1.0,
        agi_tail_multiplier=1.0,
        predicted_return_pct=None,
        intel_model_tier="agent",
        open_positions=0,
        max_open_positions=10,
        doubtful_sizing_enabled=False,
    )
    args.update(kw)
    return compute_entry_size(**args)


# ── Item 1: predicted_return_pct can only reduce quantity (never upsize) ────


def test_predicted_return_high_volatility_does_not_upsize():
    r = _size(intel_tier="approved", predicted_return_pct=2.4)  # old: x1.2 → 120
    assert r.quantity == 100
    assert r.planned_risk == Decimal("170.00")
    assert r.predicted_return_counterfactual_qty == 120  # recorded, not applied
    assert r.rejection_reason is None


def test_predicted_return_low_volatility_downsizes_reduce_only():
    r = _size(intel_tier="approved", predicted_return_pct=0.6)  # x0.8 → 80 (active lever)
    assert r.quantity == 80
    assert r.planned_risk == Decimal("136.00")
    assert r.predicted_return_counterfactual_qty == 80


def test_predicted_return_counterfactual_not_computed_outside_active_paper():
    r = _size(gate_active=False, intel_tier="approved", predicted_return_pct=2.4)
    assert r.quantity == 100
    assert r.predicted_return_counterfactual_qty is None


# ── B: doubtful 50% is an active lever; doubtful_sizing_enabled=False bypasses it ──


def test_doubtful_bypassed_when_flag_off():
    r = _size(intel_tier="doubtful")
    assert r.quantity == 100
    assert r.planned_risk == Decimal("170.00")
    assert r.doubtful_counterfactual_qty == 50


def test_doubtful_applied_when_flag_enabled():
    r = _size(intel_tier="doubtful", doubtful_sizing_enabled=True)
    assert r.quantity == 50
    assert r.planned_risk == Decimal("85.00")
    assert r.doubtful_counterfactual_qty == 50


def test_doubtful_odd_quantity_risk_is_exact_per_share():
    r = _size(base_qty=101, base_planned_risk=PER_SHARE * 101,
              intel_tier="doubtful", doubtful_sizing_enabled=True)
    assert r.quantity == 50
    assert r.planned_risk == Decimal("85.00")  # 50 x 1.70, not 171.70/2


def test_doubtful_in_shadow_mode_no_counterfactual_no_change():
    r = _size(gate_active=False, intel_tier="doubtful", doubtful_sizing_enabled=True)
    assert r.quantity == 100
    assert r.doubtful_counterfactual_qty is None


def test_doubtful_cut_floors_at_min_quantity_instead_of_rejecting():
    # an alt-agi cut shrinks an entry down TO the minimum, never out of the trade
    r = _size(base_qty=9, base_planned_risk=PER_SHARE * 9, intel_tier="doubtful",
              doubtful_sizing_enabled=True)
    assert r.rejection_reason is None and r.quantity == 5
    r = _size(base_qty=9, base_planned_risk=PER_SHARE * 9, intel_tier="doubtful")
    assert r.rejection_reason is None and r.quantity == 9


# ── Item 4 / D: one regime haircut = max(0.5, min(...)) ────────────────────


@pytest.mark.parametrize(
    "spy,vix,agi_dir,agi_tail,expected",
    [
        (False, False, 1.0, 1.0, 100),
        (True, False, 1.0, 1.0, 50),     # SPY<SMA200 alone
        (False, False, 0.75, 1.0, 75),   # alt-agi NEUTRAL alone
        (False, False, 0.5, 1.0, 50),    # alt-agi BEARISH alone
        (True, False, 0.5, 1.0, 50),     # same SMA signal twice → 50, NOT 25
        (True, False, 0.75, 1.0, 50),    # min(0.5, 0.75)
        (False, True, 1.0, 0.5, 50),     # VIX stress + tail risk → 50, NOT 25
        (True, True, 0.5, 0.5, 50),      # all four → 50, NOT 6.25
        (False, False, 0.25, 1.0, 50),   # floor at 0.5
        (False, False, 1.5, 1.0, 100),   # bad input clamped, never upsizes
    ],
)
def test_regime_haircut_min_not_product(spy, vix, agi_dir, agi_tail, expected):
    r = _size(spy_below_sma200=spy, vix_stress=vix,
              agi_direction_multiplier=agi_dir, agi_tail_multiplier=agi_tail)
    assert r.quantity == expected
    assert r.planned_risk == PER_SHARE * expected


def test_agi_regime_ignored_in_shadow_mode_local_still_applies():
    assert _size(gate_active=False, agi_direction_multiplier=0.5,
                 agi_tail_multiplier=0.5).quantity == 100
    assert _size(gate_active=False, spy_below_sma200=True,
                 agi_direction_multiplier=0.5).quantity == 50


def test_worst_case_compounding_bounded():
    """Old code: 100 →50 (doubtful) →25 (SMA200) →12 (VIX) →3 (BEARISH x tail) → reject.
    New: doubtful 0.5 (only if enabled) x one regime haircut 0.5 x haircut 0.85."""
    r = _size(intel_tier="doubtful", doubtful_sizing_enabled=True,
              spy_below_sma200=True, vix_stress=True,
              agi_direction_multiplier=0.5, agi_tail_multiplier=0.5,
              intel_model_tier="deterministic", open_positions=6, max_open_positions=10)
    assert r.quantity == 21  # 100 → 50 → 25 → floor(25 x 0.85)
    assert r.regime_factor == Decimal("0.5")
    r = _size(intel_tier="doubtful", spy_below_sma200=True, vix_stress=True,
              agi_direction_multiplier=0.5, agi_tail_multiplier=0.5)
    assert r.quantity == 50  # default flag off: regime haircut only


@pytest.mark.parametrize(
    "kw,reason",
    [
        (dict(spy_below_sma200=True), "BELOW_MIN_QUANTITY_BEAR_REGIME:4"),
        (dict(vix_stress=True), "BELOW_MIN_QUANTITY_VIX_STRESS:4"),
    ],
)
def test_regime_rejection_reasons(kw, reason):
    # the strategy's own regime rules keep their right to reject below the minimum
    r = _size(base_qty=9, base_planned_risk=PER_SHARE * 9, **kw)
    assert r.rejection_reason == reason


def test_alt_agi_regime_cut_floors_at_min_quantity():
    r = _size(base_qty=9, base_planned_risk=PER_SHARE * 9, agi_direction_multiplier=0.5)
    assert r.rejection_reason is None and r.quantity == 5


def test_deterministic_haircut_only_in_active_paper():
    kw = dict(intel_model_tier="deterministic", open_positions=6, max_open_positions=10)
    assert _size(**kw).quantity == 85
    assert _size(gate_active=False, **kw).quantity == 100
    assert _size(open_positions=5, intel_model_tier="deterministic").quantity == 100


# ── Item 2: final invariant ─────────────────────────────────────────────────


def test_invariant_clamps_to_risk_budget():
    # base risk 170 but budget only 85 → at most floor(85 / 1.70) = 50 shares
    r = _size(risk_budget=Decimal("85"))
    assert r.quantity == 50
    assert r.planned_risk == Decimal("85.00")


def test_invariant_never_exceeds_base_across_all_modifier_combinations():
    for (gate, tier, spy, vix, d, t, pred, model, opn, flag) in itertools.product(
        (True, False), ("approved", "doubtful", "unranked"), (True, False), (True, False),
        (0.5, 0.75, 1.0, 1.3), (0.5, 1.0, 2.0), (None, 0.1, 1.5, 9.0),
        ("deterministic", "agent"), (0, 9), (True, False),
    ):
        r = _size(gate_active=gate, intel_tier=tier, spy_below_sma200=spy, vix_stress=vix,
                  agi_direction_multiplier=d, agi_tail_multiplier=t, predicted_return_pct=pred,
                  intel_model_tier=model, open_positions=opn, doubtful_sizing_enabled=flag)
        assert r.quantity <= BASE_QTY
        assert r.planned_risk <= BASE_RISK
        assert r.planned_risk <= BUDGET
        assert r.quantity >= 21 or r.rejection_reason is not None  # bounded compounding


# ── Item 3: gate threshold parsing and tier rule ────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [(None, 0.5), ("", 0.5), ("  ", 0.5), ("abc", 0.5), (float("nan"), 0.5),
     (0.0, 0.0), ("0", 0.0), ("0.0", 0.0), (0.3, 0.3), (1.0, 1.0), (-1, -1.0)],
)
def test_resolve_gate_threshold(raw, expected):
    assert resolve_gate_threshold(raw) == expected


def _ranking(n: int, ranks: list[int] | None = None) -> dict:
    ranks = ranks or list(range(1, n + 1))
    return {
        "status": "COMPLETE",
        "context": {"source_type": "PAPER_ACTUAL"},
        "valid_until": "2099-01-01T00:00:00+00:00",
        "typed_output": {
            "rankings": [{"symbol": f"S{i}", "contextual_rank": r} for i, r in enumerate(ranks)]
        },
    }


def _tiers(n: int, threshold: float, ranks: list[int] | None = None) -> list[str]:
    consumer = IntelligenceConsumer("http://x", "", mode="active_paper")
    cands = [{"symbol": f"S{i}"} for i in range(n)]
    t = consumer.get_candidate_tiers(cands, _ranking(n, ranks), threshold=threshold)
    return [t[f"S{i}"] for i in range(n)]


def test_threshold_zero_disables_gate():
    assert _tiers(10, 0.0) == ["approved"] * 10
    assert _tiers(10, -0.5) == ["approved"] * 10


def test_threshold_one_or_more_all_approved():
    assert _tiers(10, 1.0) == ["approved"] * 10
    assert _tiers(3, 1.5) == ["approved"] * 3


def test_single_candidate_matches_alt_agi_rule():
    # alt-agi: 1/1 <= 0.5 is False → doubtful. Worker now agrees.
    assert _tiers(1, 0.5) == ["doubtful"]


def test_small_n_and_ties():
    assert _tiers(2, 0.5) == ["approved", "doubtful"]
    assert _tiers(3, 0.5) == ["approved", "doubtful", "doubtful"]
    assert _tiers(4, 0.5, ranks=[1, 2, 2, 4]) == ["approved", "approved", "approved", "doubtful"]
    assert _tiers(3, 0.5, ranks=[1, 0, 2]) == ["approved", "unranked", "doubtful"]


def test_tier_rule_identical_to_alt_agi_for_n_1_to_30():
    for n in range(1, 31):
        for thr in (0.25, 0.3, 0.5, 0.75):
            expected = ["approved" if r / n <= thr else "doubtful" for r in range(1, n + 1)]
            assert _tiers(n, thr) == expected, (n, thr)


@pytest.mark.asyncio
async def test_fetch_tiers_threshold_zero_from_settings_is_not_coerced_to_half():
    consumer = IntelligenceConsumer("http://x", "", mode="active_paper")
    consumer.fetch_candidate_ranking = AsyncMock(return_value=_ranking(4))  # type: ignore[method-assign]
    consumer.fetch_market_regime = AsyncMock(return_value=None)  # type: ignore[method-assign]
    sess = ORBSessionState(session_id="s", session_date=None, resolved_feed="iex",  # type: ignore[arg-type]
                           intel_consumer=consumer)
    cands = [{"symbol": f"S{i}"} for i in range(4)]
    with patch("app.orb_or_collection.settings",
               SimpleNamespace(ALT_AGI_GATE_THRESHOLD=0.0, ALT_AGI_CONSUMER_MODE="active_paper")):
        tiers = await _fetch_intel_tiers_at_freeze(cands, "snap", session=sess)
    assert tiers == {f"S{i}": "approved" for i in range(4)}


# ── Item 4: regime mapping and intraday refresh ─────────────────────────────


def test_regime_size_factors_mapping():
    assert regime_size_factors({"direction": "BEARISH"}) == (0.5, 1.0)
    assert regime_size_factors({"direction": "NEUTRAL"}) == (0.75, 1.0)
    assert regime_size_factors({"direction": "BULLISH"}) == (1.0, 1.0)
    assert regime_size_factors({"direction": "BULLISH", "tail_scenarios": [
        {"scenario": "elevated_tail_risk", "prob_estimate": 0.08}]}) == (1.0, 0.5)
    assert regime_size_factors({"direction": "BULLISH", "tail_scenarios": [
        {"scenario": "elevated_tail_risk", "prob_estimate": 0.07}]}) == (1.0, 1.0)
    assert regime_size_factors(None) is None


def _sess_with(regime_return):
    consumer = IntelligenceConsumer("http://x", "", mode="active_paper")
    consumer.fetch_market_regime = AsyncMock(return_value=regime_return)  # type: ignore[method-assign]
    return ORBSessionState(session_id="s", session_date=None, resolved_feed="iex",  # type: ignore[arg-type]
                           intel_consumer=consumer)


@pytest.mark.asyncio
async def test_refresh_market_regime_updates_factors():
    sess = _sess_with({"direction": "BEARISH"})
    assert await _refresh_market_regime(session=sess) is True
    assert (sess.agi_direction_multiplier, sess.agi_tail_multiplier) == (0.5, 1.0)
    assert sess.regime_multiplier == 0.5
    assert sess.regime_fetched_at is not None


@pytest.mark.asyncio
async def test_refresh_market_regime_keeps_prior_factors_when_unavailable():
    sess = _sess_with(None)
    sess.agi_direction_multiplier = 0.5
    assert await _refresh_market_regime(session=sess) is False
    assert sess.agi_direction_multiplier == 0.5  # never reset upward on failure


@pytest.mark.asyncio
async def test_tier_fetch_also_refreshes_regime():
    """09:35:30 / 09:39:30 / 10:30 tier fetches pick up the 09:35 regime record."""
    sess = _sess_with({"direction": "NEUTRAL"})
    sess.intel_consumer.fetch_candidate_ranking = AsyncMock(return_value=None)
    await _fetch_intel_tiers_at_freeze([{"symbol": "A"}], "snap", session=sess)
    assert sess.agi_direction_multiplier == 0.75


def test_process_breakout_signal_routes_sizing_through_compute_entry_size():
    import inspect

    from app import orb_entry

    # sizing moved out of process_breakout_signal into its _size_entry helper
    src = inspect.getsource(orb_entry._size_entry)
    assert "compute_entry_size(" in src
    assert "disabled_levers=sess.agi_levers_disabled" in src
    assert "_scale" not in src  # no inline predicted-return scaling left
