"""Tests for _calculate_entry_limit — pure function, no mocks needed.

ALT-ORB-01 has no profit target (RULE_MANIFEST["exit_rule"] == "stop_or_eod"),
so entry pricing returns only the submitted limit.
"""
from __future__ import annotations

from decimal import Decimal

from app.research.alt_orb import RULE_MANIFEST


def _price(entry: str, or_high: str, ask: str, etf: bool = False, retest: bool = False):
    from app.orb_entry import _calculate_entry_limit
    return _calculate_entry_limit(
        entry_limit=Decimal(entry),
        or_high=Decimal(or_high),
        is_etf_floor=etf,
        is_retest_entry=retest,
        ask=Decimal(ask),
    )


def test_exit_rule_is_stop_or_eod_and_no_profit_target():
    assert RULE_MANIFEST["exit_rule"][0] == "stop_or_eod"
    assert "profit_target_r" not in RULE_MANIFEST


def test_normal_entry_submitted_limit_unchanged():
    assert _price("100.00", "99.50", "99.80") == Decimal("100.00")


def test_retest_entry_rests_at_entry_limit():
    # Never chase the last print: an 8% extended stock would otherwise fill near the top.
    assert _price("100.00", "99.50", "108.00", retest=True) == Decimal("100.00")


def test_retest_etf_floor_ignores_retest_shift():
    assert _price("738.00", "737.50", "738.80", etf=True, retest=True) == Decimal("738.00")


def test_etf_floor_no_retest_adjustment():
    assert _price("738.00", "737.50", "738.50", etf=True) == Decimal("738.00")
