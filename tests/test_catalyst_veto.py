"""catalyst_veto lever: alt-agi SEC-filing veto polled after the freeze (skip-only, fail-open)."""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config import settings
from app.execution.intents import AccountState, ORBSessionState
from app.orb_utilities import AGI_LEVERS, LEVER_CATALYST_VETO, disabled_agi_levers
from app.services.intelligence_consumer import IntelligenceConsumer

D = date(2030, 1, 3)
ACCOUNT = AccountState(id="A", account_number="A", equity=Decimal("100000"),
                       cash=Decimal("100000"), buying_power=Decimal("400000"))


def _sess(**kw) -> ORBSessionState:
    s = ORBSessionState(session_id="sid-cv", session_date=D, **kw)
    s.candidates = [{"symbol": "AAAA"}, {"symbol": "BBBB"}, {"symbol": "CCCC"}]
    return s


def test_lever_registered_and_switchable(monkeypatch):
    assert LEVER_CATALYST_VETO in AGI_LEVERS
    monkeypatch.setattr(settings, "ALT_AGI_LEVERS_DISABLED", "catalyst_veto")
    assert LEVER_CATALYST_VETO in disabled_agi_levers()
    monkeypatch.setattr(settings, "ALT_AGI_LEVERS_DISABLED", "")
    monkeypatch.setattr(settings, "ALT_AGI_LEVERS_ENABLED", False)
    assert LEVER_CATALYST_VETO in disabled_agi_levers()


def test_rejection_reason_codes():
    from app.orb_risk import catalyst_veto_rejection_reason as r

    assert r(["OFFERING_PRICED", "DELISTING"]) == "CATALYST_VETO:DELISTING,OFFERING_PRICED"
    assert r([]) == "CATALYST_VETO" and r(None) == "CATALYST_VETO"


async def test_entry_gate_refuses_vetoed_symbol_unless_lever_off():
    from app.orb_risk import KillSwitch, check_entry_allowed

    with patch("app.orb_risk.read_kill_switch", AsyncMock(return_value=KillSwitch())), \
         patch("app.orb_risk.is_macro_blackout_day", return_value=None):
        s = _sess()
        s.catalyst_vetoed = {"AAAA": ["OFFERING_PRICED"]}
        assert await check_entry_allowed("AAAA", ACCOUNT, s) == "CATALYST_VETO:OFFERING_PRICED"
        assert await check_entry_allowed("BBBB", ACCOUNT, s) is None
        off = _sess(agi_levers_disabled=frozenset({LEVER_CATALYST_VETO}))
        off.catalyst_vetoed = {"AAAA": ["OFFERING_PRICED"]}
        assert await check_entry_allowed("AAAA", ACCOUNT, off) is None


async def test_veto_is_persisted_as_signal_rejection():
    from app import orb_entry, orb_risk
    from app.orb_risk import KillSwitch

    s = _sess()
    s.catalyst_vetoed = {"AAAA": ["UNREGISTERED_EQUITY_SALE"]}
    cand = {"symbol": "AAAA", "entry_limit": Decimal("20.10"), "or_high": Decimal("20.00"),
            "stop_reference": Decimal("19.00")}
    now = datetime(2030, 1, 3, 15, 0, tzinfo=UTC)
    alloc = AsyncMock()
    with patch.object(orb_entry, "_check_symbol_exclusion", AsyncMock(return_value=True)), \
         patch.object(orb_entry, "_check_entry_preconditions", return_value=None), \
         patch.object(orb_risk, "read_kill_switch", AsyncMock(return_value=KillSwitch())), \
         patch.object(orb_risk, "is_macro_blackout_day", return_value=None), \
         patch.object(orb_entry, "_compute_entry_allocation", alloc), \
         patch.object(orb_entry, "_persist_signal_rejection", AsyncMock()) as rej:
        await orb_entry.process_breakout_signal(
            "sid-cv", cand, Decimal("20.05"), now, now, ACCOUNT, AsyncMock(),
            now.replace(hour=21), now, session=s,
        )
    assert rej.call_args.args[-1] == "CATALYST_VETO:UNREGISTERED_EQUITY_SALE"
    alloc.assert_not_awaited()


async def test_refresh_asks_only_pending_symbols_and_is_sticky():
    from app.orb_session import refresh_catalyst_vetoes

    s = _sess()
    s.session_entries = {"BBBB"}
    s.intel_consumer = MagicMock()
    s.intel_consumer.fetch_catalyst_vetoes = AsyncMock(return_value={"AAAA": ["OFFERING_PRICED"],
                                                                     "ZZZZ": ["DELISTING"]})
    new = await refresh_catalyst_vetoes(session=s)
    assert new == {"AAAA": ["OFFERING_PRICED"]}               # unasked symbols ignored
    s.intel_consumer.fetch_catalyst_vetoes.assert_awaited_once_with("2030-01-03", ["AAAA", "CCCC"])
    assert s.catalyst_vetoed == {"AAAA": ["OFFERING_PRICED"]}
    s.intel_consumer.fetch_catalyst_vetoes = AsyncMock(return_value={})
    await refresh_catalyst_vetoes(session=s)
    s.intel_consumer.fetch_catalyst_vetoes.assert_awaited_once_with("2030-01-03", ["CCCC"])
    assert s.catalyst_vetoed == {"AAAA": ["OFFERING_PRICED"]}  # sticky
    st = s.session_stats["catalyst_veto"]
    assert st["polls"] == 2 and st["errors"] == 0 and st["vetoed"] == {"AAAA": ["OFFERING_PRICED"]}


async def test_refresh_fails_open():
    from app.orb_session import refresh_catalyst_vetoes

    s = _sess()
    s.intel_consumer = MagicMock()
    s.intel_consumer.fetch_catalyst_vetoes = AsyncMock(side_effect=httpx.ConnectError("down"))
    assert await refresh_catalyst_vetoes(session=s) == {}
    assert s.catalyst_vetoed == {}
    assert s.session_stats["catalyst_veto"]["errors"] == 1
    assert s.session_stats["catalyst_veto"]["last_error"] == "ConnectError"


async def test_poll_loop_stops_when_entries_close(monkeypatch):
    from app import orb_session

    s = _sess()
    calls = 0

    async def fake_refresh(session=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            session.new_entries_open = False
        return {}

    monkeypatch.setattr(orb_session, "refresh_catalyst_vetoes", fake_refresh)
    monkeypatch.setattr(settings, "ALT_AGI_CATALYST_VETO_POLL_SECONDS", 15.0)
    with patch("app.orb_session.asyncio.sleep", AsyncMock()):
        await asyncio.wait_for(orb_session._poll_catalyst_vetoes(session=s), 2)
    assert calls == 2


def _consumer(handler) -> IntelligenceConsumer:
    c = IntelligenceConsumer.__new__(IntelligenceConsumer)
    c._base = "http://agi"
    c._token = "tok"
    c._mode = "active_paper"
    c.api_configured = True
    return c


async def test_consumer_parses_vetoes(monkeypatch):
    c = _consumer(None)
    seen = {}

    async def fake_get(path, params=None, timeout=None):
        seen.update(path=path, params=params, timeout=timeout)
        return {"symbols": {
            "AAAA": {"veto": True, "reasons": ["OFFERING_PRICED", "OFFERING_PRICED"]},
            "BBBB": {"veto": False, "reasons": []},
            "CCCC": {"status": "UNAVAILABLE", "veto": False},
            "EVIL": {"veto": True, "reasons": ["X"]}}}

    monkeypatch.setattr(c, "_get", fake_get)
    out = await c.fetch_catalyst_vetoes("2030-01-03", ["cccc", "AAAA", "BBBB"])
    assert out == {"AAAA": ["OFFERING_PRICED"]}
    assert seen["path"] == "/v1/market-data/catalyst-vetoes"
    assert seen["params"] == {"session_date": "2030-01-03", "symbols": "AAAA,BBBB,CCCC"}
    assert seen["timeout"] == settings.ALT_AGI_CATALYST_VETO_TIMEOUT_SECONDS

    async def bad_get(path, params=None, timeout=None):
        return {"nope": 1}

    monkeypatch.setattr(c, "_get", bad_get)
    with pytest.raises(ValueError):
        await c.fetch_catalyst_vetoes("2030-01-03", ["AAAA"])
    assert await c.fetch_catalyst_vetoes("2030-01-03", []) == {}


async def test_restore_keeps_catalyst_vetoes():
    from app.orb_restore import _restore_session_state_from_db

    rows = MagicMock(mappings=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[]))))
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[rows, rows, rows])
    cv = {"polls": 4, "errors": 0, "vetoed": {"AAAA": ["DELISTING"]}}

    async def _scalar(stmt, _params=None):
        return cv if "'catalyst_veto'" in str(stmt) else None

    db.scalar = _scalar
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    for disabled, expected in ((frozenset(), {"AAAA": ["DELISTING"]}),
                               (frozenset({LEVER_CATALYST_VETO}), {})):
        db.execute = AsyncMock(side_effect=[rows, rows, rows])
        s = ORBSessionState(session_id="sid", session_date=D, agi_levers_disabled=disabled)
        with patch("app.orb_restore._sessions", return_value=ctx):
            await _restore_session_state_from_db("sid", session=s)
        assert s.catalyst_vetoed == expected
        assert s.session_stats["catalyst_veto"] == cv



async def test_repeated_poll_failures_alert_once(monkeypatch):
    from app import alerting
    from app.orb_session import refresh_catalyst_vetoes

    fired = []
    monkeypatch.setattr(alerting, "fire", lambda event, msg, severity="critical", **kw: fired.append(event))
    s = _sess()
    s.intel_consumer = MagicMock()
    s.intel_consumer.fetch_catalyst_vetoes = AsyncMock(side_effect=httpx.ConnectError("down"))
    for _ in range(5):
        await refresh_catalyst_vetoes(session=s)
    assert fired == ["catalyst_veto_unavailable"]
    s.intel_consumer.fetch_catalyst_vetoes = AsyncMock(return_value={})
    await refresh_catalyst_vetoes(session=s)
    assert s.session_stats["catalyst_veto"]["consecutive_errors"] == 0
