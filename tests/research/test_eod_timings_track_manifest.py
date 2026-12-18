"""The research replay and alt_orb EOD timings come from RULE_MANIFEST, as live does
(app/orb_eod.py). No hard-coded 30/15-minute values may drift from the manifest."""
from __future__ import annotations

import inspect
import re
from datetime import UTC, datetime, timedelta

import pytest

from app.research import alt_orb, orb_replay

CLOSE = datetime(2030, 1, 2, 21, 0, tzinfo=UTC)


def test_deltas_equal_manifest_values():
    m = alt_orb.RULE_MANIFEST
    assert alt_orb._ENTRY_CUTOFF_DELTA == timedelta(
        minutes=int(m["entry_cutoff_min_before_close"][0]))
    assert alt_orb.EOD_LIQUIDATION_DELTA == timedelta(
        minutes=int(m["eod_liquidation_min_before_close"][0]))


@pytest.mark.parametrize("cutoff_min,eod_min", [(30, 15), (45, 10)])
def test_time_helpers_follow_the_deltas(monkeypatch, cutoff_min, eod_min):
    monkeypatch.setattr(alt_orb, "_ENTRY_CUTOFF_DELTA", timedelta(minutes=cutoff_min))
    monkeypatch.setattr(alt_orb, "EOD_LIQUIDATION_DELTA", timedelta(minutes=eod_min))
    assert alt_orb.entry_cutoff_time(CLOSE) == CLOSE - timedelta(minutes=cutoff_min)
    assert alt_orb.eod_liquidation_time(CLOSE) == CLOSE - timedelta(minutes=eod_min)
    ok, reason = alt_orb.is_entry_eligible(
        {"is_bullish": True}, CLOSE - timedelta(minutes=cutoff_min), CLOSE,
        CLOSE - timedelta(hours=6))
    assert (ok, reason) == (False, "ENTRY_WINDOW_CLOSED")


def test_replay_uses_manifest_helpers_not_literals():
    for fn, helper in ((orb_replay.simulate_session_entries,
                        "alt_orb.entry_cutoff_time(session_close)"),
                       (orb_replay.simulate_exits, "alt_orb.eod_liquidation_time(session_close)")):
        src = inspect.getsource(fn)
        assert helper in src
        assert not re.search(r"session_close\s*-\s*timedelta\(minutes=", src)
    assert not hasattr(alt_orb, "_EOD_LIQUIDATION_DELTA")  # the hard-coded duplicate is gone
