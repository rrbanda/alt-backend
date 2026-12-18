"""Live regime playbooks (app/research/alt_orb.py): selection, validation and the
per-session apply / reset of entry cutoff, EOD liquidation and breakeven."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.research import alt_orb

CLOSE = datetime(2030, 1, 3, 21, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _reset():
    alt_orb.apply_session_playbook(None)
    yield
    alt_orb.apply_session_playbook(None)


def test_manifest_default_is_empty_and_noop():
    assert alt_orb.RULE_MANIFEST["regime_playbooks"][0] == {}
    assert alt_orb.active_playbook(True, True) == (None, {})
    base_cut = alt_orb.entry_cutoff_time(CLOSE)
    base_eod = alt_orb.eod_liquidation_time(CLOSE)
    assert alt_orb.apply_session_playbook({}) == {}
    assert alt_orb.entry_cutoff_time(CLOSE) == base_cut and alt_orb.eod_liquidation_time(CLOSE) == base_eod
    assert alt_orb.session_breakeven_at_r() == alt_orb.RULE_MANIFEST["breakeven_at_r"][0]


def test_first_matching_condition_wins():
    books = {"spy_below_sma200": {"eod_liquidation_min_before_close": 25},
             "vix_stress": {"breakeven_at_r": "1.0"}}
    assert alt_orb.active_playbook(True, True, books) == ("spy_below_sma200",
                                                          {"eod_liquidation_min_before_close": 25})
    assert alt_orb.active_playbook(False, True, books) == ("vix_stress", {"breakeven_at_r": "1.0"})
    assert alt_orb.active_playbook(False, False, books) == (None, {})
    assert alt_orb.active_playbook(True, False, {"spy_below_sma200": {}}) == (None, {})


def test_apply_then_reset():
    applied = alt_orb.apply_session_playbook({"entry_cutoff_min_before_close": 60,
                                              "eod_liquidation_min_before_close": 25,
                                              "breakeven_at_r": "1.0"})
    assert applied["breakeven_at_r"] == "1.0"
    assert alt_orb.entry_cutoff_time(CLOSE) == CLOSE - timedelta(minutes=60)
    assert alt_orb.eod_liquidation_time(CLOSE) == CLOSE - timedelta(minutes=25)
    assert alt_orb.session_breakeven_at_r() == Decimal("1.0")
    alt_orb.apply_session_playbook(None)       # next session without a playbook
    assert alt_orb.entry_cutoff_time(CLOSE) == CLOSE - timedelta(
        minutes=alt_orb.RULE_MANIFEST["entry_cutoff_min_before_close"][0])
    assert alt_orb.session_breakeven_at_r() is alt_orb.RULE_MANIFEST["breakeven_at_r"][0]


@pytest.mark.parametrize("values", [
    {"top_n": 10},
    {"eod_liquidation_min_before_close": 0},
    {"eod_liquidation_min_before_close": True},
    {"breakeven_at_r": "-1"},
    {"breakeven_at_r": "abc"},
    {"entry_cutoff_min_before_close": 10, "eod_liquidation_min_before_close": 20},
])
def test_invalid_playbook_keeps_base_rules(values):
    assert alt_orb.validate_playbook_values(values)
    base = alt_orb.eod_liquidation_time(CLOSE)
    assert alt_orb.apply_session_playbook(values) == {}
    assert alt_orb.eod_liquidation_time(CLOSE) == base


async def test_breakeven_reads_session_value(monkeypatch):
    """orb_stops breakeven manager returns early when the session's trigger is None
    and proceeds (reads the position) when a playbook enables it."""
    from unittest.mock import MagicMock

    from app import orb_stops
    from app.execution.intents import ORBSessionState
    sess = ORBSessionState(session_id="s", session_date=CLOSE.date())
    opened = MagicMock(side_effect=RuntimeError("db touched"))
    monkeypatch.setattr(orb_stops, "_sessions", opened)
    fn = orb_stops._check_and_move_breakeven
    alt_orb.apply_session_playbook(None)
    if alt_orb.session_breakeven_at_r() is None:
        await fn("pid", MagicMock(), session=sess)
        opened.assert_not_called()
    alt_orb.apply_session_playbook({"breakeven_at_r": "1.0"})
    try:
        await fn("pid", MagicMock(), session=sess)
    except RuntimeError:
        pass
    assert opened.called
