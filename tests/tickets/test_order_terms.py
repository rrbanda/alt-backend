"""
AR-002: bracket order terms — TIF conflict resolution tests.

The OTO single-TIF constraint is gone.  Bracket order class gives
DAY entry + GTC stop natively.  E04 gate replaces the old veto.
"""

from decimal import Decimal

import pytest

from app.brokers.alpaca_order_terms import (
    ORDER_CLASS,
    ENTRY_TIF,
    STOP_TIF,
    OrderTerms,
    lifetime_vetoes,
    profile_vetoes,
    vetoes,
)


def test_bracket_constants():
    assert ORDER_CLASS == "bracket"
    assert ENTRY_TIF == "DAY"
    assert STOP_TIF == "GTC"


def test_lifetime_vetoes_day_gtc_is_valid():
    """DAY entry + GTC stop must produce zero lifetime vetoes with bracket."""
    result = lifetime_vetoes("DAY", "GTC")
    assert result == [], f"Expected no vetoes, got {result}"


def test_lifetime_vetoes_oto_conflict_gone():
    """ALPACA_OTO_INDEPENDENT_TIF_UNSUPPORTED must NOT appear for DAY+GTC."""
    result = lifetime_vetoes("DAY", "GTC")
    assert "ALPACA_OTO_INDEPENDENT_TIF_UNSUPPORTED" not in result


def test_lifetime_vetoes_wrong_entry_tif():
    result = lifetime_vetoes("GTC", "GTC")
    assert "ORDER_LIFETIMES_OUTSIDE_POLICY" in result


def test_lifetime_vetoes_wrong_stop_tif():
    result = lifetime_vetoes("DAY", "DAY")
    assert "ORDER_LIFETIMES_OUTSIDE_POLICY" in result


def test_profile_vetoes_contains_e04_gate():
    """Submission must remain blocked until E04 is obtained."""
    result = profile_vetoes()
    assert "E04_PAPER_OBSERVATION_REQUIRED" in result


def test_profile_vetoes_no_longer_contains_oto_conflict():
    result = profile_vetoes()
    assert "ALPACA_OTO_INDEPENDENT_TIF_UNSUPPORTED" not in result


def test_profile_vetoes_no_longer_contains_partial_fill_veto():
    """Bracket handles partial fills automatically via child-stop sizing."""
    result = profile_vetoes()
    assert "PARTIAL_FILL_PROTECTION_UNQUALIFIED" not in result


def test_vetoes_valid_terms():
    terms = OrderTerms(
        entry_tif="DAY",
        stop_tif="GTC",
        units=Decimal("49"),
        limit_usd=Decimal("83.03"),
        stop_usd=Decimal("75.80"),
    )
    assert vetoes(terms) == []


def test_vetoes_fractional_units():
    terms = OrderTerms(
        entry_tif="DAY",
        stop_tif="GTC",
        units=Decimal("49.5"),
        limit_usd=Decimal("83.03"),
        stop_usd=Decimal("75.80"),
    )
    assert "WHOLE_LONG_UNITS_REQUIRED" in vetoes(terms)


def test_vetoes_zero_units():
    terms = OrderTerms(
        entry_tif="DAY",
        stop_tif="GTC",
        units=Decimal("0"),
        limit_usd=Decimal("83.03"),
        stop_usd=Decimal("75.80"),
    )
    assert "WHOLE_LONG_UNITS_REQUIRED" in vetoes(terms)


def test_vetoes_stop_above_limit():
    terms = OrderTerms(
        entry_tif="DAY",
        stop_tif="GTC",
        units=Decimal("49"),
        limit_usd=Decimal("75.80"),  # limit below stop
        stop_usd=Decimal("83.03"),
    )
    assert "INVALID_LIMIT_STOP_TERMS" in vetoes(terms)


def test_vetoes_negative_stop():
    terms = OrderTerms(
        entry_tif="DAY",
        stop_tif="GTC",
        units=Decimal("49"),
        limit_usd=Decimal("83.03"),
        stop_usd=Decimal("-1"),
    )
    assert "INVALID_LIMIT_STOP_TERMS" in vetoes(terms)


def test_vetoes_wrong_entry_tif_adds_policy_veto():
    terms = OrderTerms(
        entry_tif="GTC",
        stop_tif="GTC",
        units=Decimal("49"),
        limit_usd=Decimal("83.03"),
        stop_usd=Decimal("75.80"),
    )
    assert "ORDER_LIFETIMES_OUTSIDE_POLICY" in vetoes(terms)


def test_t1_oracle_terms_are_veto_free():
    """T1 oracle: 49 shares, bound 83.03, stop 75.80 — no term vetoes."""
    terms = OrderTerms(
        entry_tif="DAY",
        stop_tif="GTC",
        units=Decimal("49"),
        limit_usd=Decimal("83.03"),
        stop_usd=Decimal("75.80"),
    )
    assert vetoes(terms) == []
