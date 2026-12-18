"""Live regime playbooks (app/research/alt_orb.py): selection, validation and the
per-session rules (ORBSessionState.rules) for entry cutoff, EOD liquidation and breakeven."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app import orb_stops
from app.execution.intents import ORBSessionState
from app.research import alt_orb

CLOSE = datetime(2030, 1, 3, 21, 0, tzinfo=UTC)
BASE = alt_orb.BASE_RULES


def test_manifest_default_is_empty_and_noop():
    assert alt_orb.RULE_MANIFEST["regime_playbooks"][0] == {}
    assert alt_orb.active_playbook(True, True) == (None, {})
    assert alt_orb.session_rules({}) == (BASE, {})
    assert alt_orb.session_rules(None) == (BASE, {})
    assert BASE.breakeven_at_r == alt_orb.RULE_MANIFEST["breakeven_at_r"][0]
    assert ORBSessionState(session_id="s", session_date=CLOSE.date()).rules is BASE


def test_first_matching_condition_wins():
    books = {"spy_below_sma200": {"eod_liquidation_min_before_close": 25},
             "vix_stress": {"breakeven_at_r": "1.0"}}
    assert alt_orb.active_playbook(True, True, books) == ("spy_below_sma200",
                                                          {"eod_liquidation_min_before_close": 25})
    assert alt_orb.active_playbook(False, True, books) == ("vix_stress", {"breakeven_at_r": "1.0"})
    assert alt_orb.active_playbook(False, False, books) == (None, {})
    assert alt_orb.active_playbook(True, False, {"spy_below_sma200": {}}) == (None, {})


def test_playbook_rules_are_per_session_and_never_global():
    rules, applied = alt_orb.session_rules({"entry_cutoff_min_before_close": 60,
                                            "eod_liquidation_min_before_close": 25,
                                            "breakeven_at_r": "1.0"})
    assert applied["breakeven_at_r"] == "1.0"
    assert alt_orb.entry_cutoff_time(CLOSE, rules) == CLOSE - timedelta(minutes=60)
    assert alt_orb.eod_liquidation_time(CLOSE, rules) == CLOSE - timedelta(minutes=25)
    assert rules.breakeven_at_r == Decimal("1.0")
    # building one session's rules changes nothing for anyone else (no module state)
    assert alt_orb.entry_cutoff_time(CLOSE) == CLOSE - timedelta(
        minutes=alt_orb.RULE_MANIFEST["entry_cutoff_min_before_close"][0])
    assert alt_orb.BASE_RULES is BASE and BASE.breakeven_at_r is alt_orb.RULE_MANIFEST[
        "breakeven_at_r"][0]
    ok, reason = alt_orb.is_entry_eligible({"is_bullish": True}, CLOSE - timedelta(minutes=45),
                                           CLOSE, CLOSE - timedelta(hours=6), rules)
    assert (ok, reason) == (False, "ENTRY_WINDOW_CLOSED")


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
    assert alt_orb.session_rules(values) == (BASE, {})


async def test_breakeven_reads_session_value(monkeypatch):
    """orb_stops breakeven manager returns early when the session's trigger is None
    and proceeds (reads the position) when the session's playbook enables it."""
    opened = MagicMock(side_effect=RuntimeError("db touched"))
    monkeypatch.setattr(orb_stops, "_sessions", opened)
    fn = orb_stops._check_and_move_breakeven
    off = ORBSessionState(session_id="s", session_date=CLOSE.date(),
                          rules=alt_orb.session_rules({"breakeven_at_r": None})[0])
    await fn("pid", MagicMock(), session=off)
    opened.assert_not_called()
    on = ORBSessionState(session_id="s", session_date=CLOSE.date(),
                         rules=alt_orb.session_rules({"breakeven_at_r": "1.0"})[0])
    try:
        await fn("pid", MagicMock(), session=on)
    except RuntimeError:
        pass
    assert opened.called
