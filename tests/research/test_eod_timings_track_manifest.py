"""The alt_orb EOD timings come from RULE_MANIFEST, as live does (app/orb_eod.py).
No hard-coded 30/15-minute values may drift from the manifest."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.research import alt_orb

CLOSE = datetime(2030, 1, 2, 21, 0, tzinfo=UTC)


def test_deltas_equal_manifest_values():
    m = alt_orb.RULE_MANIFEST
    assert alt_orb._ENTRY_CUTOFF_DELTA == timedelta(
        minutes=int(m["entry_cutoff_min_before_close"][0]))
    assert alt_orb.EOD_LIQUIDATION_DELTA == timedelta(
        minutes=int(m["eod_liquidation_min_before_close"][0]))
    assert not hasattr(alt_orb, "_EOD_LIQUIDATION_DELTA")  # the hard-coded duplicate is gone


@pytest.mark.parametrize("cutoff_min,eod_min", [(30, 15), (45, 10)])
def test_time_helpers_follow_the_session_rules(cutoff_min, eod_min):
    rules = alt_orb.SessionRules(entry_cutoff=timedelta(minutes=cutoff_min),
                                 eod_liquidation=timedelta(minutes=eod_min), breakeven_at_r=None)
    assert alt_orb.entry_cutoff_time(CLOSE, rules) == CLOSE - timedelta(minutes=cutoff_min)
    assert alt_orb.eod_liquidation_time(CLOSE, rules) == CLOSE - timedelta(minutes=eod_min)
    ok, reason = alt_orb.is_entry_eligible(
        {"is_bullish": True}, CLOSE - timedelta(minutes=cutoff_min), CLOSE,
        CLOSE - timedelta(hours=6), rules)
    assert (ok, reason) == (False, "ENTRY_WINDOW_CLOSED")


def test_base_rules_are_the_manifest_values():
    b = alt_orb.BASE_RULES
    assert alt_orb.entry_cutoff_time(CLOSE) == CLOSE - b.entry_cutoff
    assert b.entry_cutoff == alt_orb._ENTRY_CUTOFF_DELTA
    assert b.eod_liquidation == alt_orb.EOD_LIQUIDATION_DELTA
