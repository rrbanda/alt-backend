"""Tests for _calculate_bracket_pricing — pure function, no mocks needed."""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest

from app.research.alt_orb import RULE_MANIFEST, tick_round_down

TARGET_R = RULE_MANIFEST["profit_target_r"][0]  # Decimal("2.0")


def _price(entry: str, stop: str, or_high: str, ask: str,
           etf: bool = False, retest: bool = False):
    from app.orb_entry import _calculate_bracket_pricing
    return _calculate_bracket_pricing(
        entry_limit=Decimal(entry),
        stop_ref=Decimal(stop),
        or_high=Decimal(or_high),
        is_etf_floor=etf,
        is_retest_entry=retest,
        ask=Decimal(ask),
    )


# ---------------------------------------------------------------------------
# Normal (non-retest, non-ETF) entries
# ---------------------------------------------------------------------------


def test_normal_entry_submitted_limit_unchanged():
    """Non-retest, non-ETF: submitted_limit == entry_limit."""
    submitted, target = _price("100.00", "95.00", "99.50", "99.80")
    assert submitted == Decimal("100.00")


def test_normal_entry_target_is_2r():
    """Target == submitted_limit + 2 × risk_per_share (including cost reserve)."""
    submitted, target = _price("100.00", "95.00", "99.50", "99.80")
    # risk = 100.00 - 95.00 + COST_RESERVE(0.01) = 5.01; target = 100.00 + 2.0 * 5.01 = 110.02
    expected = tick_round_down(Decimal("100.00") + TARGET_R * Decimal("5.01"))
    assert target == expected


def test_zero_risk_no_target():
    """When stop == entry, risk equals only the cost reserve — a small target is computed."""
    submitted, target = _price("100.00", "100.00", "99.50", "99.80")
    # risk = 0 + COST_RESERVE(0.01) = 0.01; target = 100.00 + 2.0 * 0.01 = 100.02
    expected = tick_round_down(Decimal("100.00") + TARGET_R * Decimal("0.01"))
    assert target == expected


def test_inverted_stop_no_target():
    """When stop > entry (inverted), target must be None."""
    submitted, target = _price("100.00", "101.00", "99.50", "99.80")
    assert target is None


def test_negative_stop_no_target():
    """When stop_ref is zero/negative, target must be None."""
    submitted, target = _price("100.00", "0.00", "99.50", "99.80")
    assert target is None


# ---------------------------------------------------------------------------
# Retest entries
# ---------------------------------------------------------------------------


def test_retest_entry_shifts_limit_to_ask():
    """Retest entry: submitted_limit = ask + ATR_buffer (ask > OR_high)."""
    # entry_limit = OR_high + 0.025*ATR = 99.50 + 0.50 = 100.00
    # ask = 100.60 (above OR_high, so it's a retest)
    # atr_buffer = entry_limit - or_high = 100.00 - 99.50 = 0.50
    # submitted = ask + atr_buffer = 100.60 + 0.50 = 101.10
    submitted, target = _price("100.00", "95.00", "99.50", "100.60", retest=True)
    assert submitted == Decimal("101.10")


def test_retest_entry_target_uses_entry_limit_risk():
    """Retest target anchors risk to entry_limit, not the shifted submitted_limit.

    submitted_limit shifts up with ask on retests, but position sizing was
    calculated against entry_limit (0.10×ATR risk). Using submitted_limit
    would inflate the target and mismatch the actual dollar risk locked in.
    """
    submitted, target = _price("100.00", "95.00", "99.50", "100.60", retest=True)
    # submitted = 101.10; risk anchored to entry_limit: 100.00 - 95.00 + COST_RESERVE(0.01) = 5.01
    risk = Decimal("100.00") - Decimal("95.00") + Decimal("0.01")
    expected = tick_round_down(submitted + TARGET_R * risk)
    assert target == expected


def test_retest_etf_floor_ignores_retest_shift():
    """ETF floor entries never get retest limit shift — always use entry_limit."""
    # Even if is_retest_entry=True, ETF floor skips the retest adjustment
    submitted, _ = _price("738.00", "733.00", "737.50", "738.80",
                           etf=True, retest=True)
    assert submitted == Decimal("738.00")


# ---------------------------------------------------------------------------
# ETF floor entries
# ---------------------------------------------------------------------------


def test_etf_floor_no_retest_adjustment():
    """ETF floor entries use entry_limit unchanged (market order path)."""
    submitted, target = _price("738.00", "733.00", "737.50", "738.50", etf=True)
    assert submitted == Decimal("738.00")


def test_etf_floor_target_computed():
    """ETF floor still computes a bracket target."""
    submitted, target = _price("738.00", "733.00", "737.50", "738.50", etf=True)
    # risk = 738 - 733 + COST_RESERVE(0.01) = 5.01; target = 738 + 2*5.01 = 748.02
    expected = tick_round_down(Decimal("738.00") + TARGET_R * Decimal("5.01"))
    assert target == expected


# ---------------------------------------------------------------------------
# Tick rounding
# ---------------------------------------------------------------------------


def test_target_is_tick_rounded():
    """Target must pass through tick_round_down — not raw arithmetic."""
    submitted, target = _price("100.00", "95.00", "99.50", "99.80")
    # risk includes COST_RESERVE_PER_SHARE = 0.01
    raw = Decimal("100.00") + TARGET_R * Decimal("5.01")
    assert target == tick_round_down(raw)
