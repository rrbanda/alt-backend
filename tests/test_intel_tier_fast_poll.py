"""Post-freeze fast poll for alt-agi's CandidateRanking.

Regression (2026-12-17): freeze 09:35:30, ranking published 09:35:47, first entries at
09:36-09:38. Tiers were fetched once at freeze (always a miss) and then only after 4
minutes, so 7 of 8 entries were attributed "unranked"; only FLNC (10:28) got its tier.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app import orb_session
from app.execution.intents import ORBSessionState
from app.services import intelligence_consumer as ic


def _sess() -> ORBSessionState:
    s = ORBSessionState(session_id="sid", session_date=date(2026, 12, 17))
    s.new_entries_open = True
    return s


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(orb_session, "_INTEL_FAST_POLL_SECONDS", 0.01)
    monkeypatch.setattr(orb_session, "_INTEL_FAST_POLL_WINDOW_SECONDS", 0.2)


async def test_poll_applies_tiers_as_soon_as_the_ranking_appears():
    sess = _sess()
    fetch = AsyncMock(side_effect=[{"NVDA": "unranked"}, {"NVDA": "unranked"},
                                   {"NVDA": "approved", "FLNC": "doubtful"}])
    with patch.object(orb_session, "_fetch_intel_tiers_at_freeze", fetch):
        await orb_session._poll_intel_tiers_after_freeze([{"symbol": "NVDA"}], "snap", session=sess)
    assert fetch.await_count == 3                       # stopped once a tier arrived
    assert all(c.kwargs.get("fresh") is True for c in fetch.await_args_list)
    assert all(c.kwargs.get("session") is sess for c in fetch.await_args_list)


async def test_poll_gives_up_after_the_window_and_never_raises():
    sess = _sess()
    fetch = AsyncMock(return_value={})                  # ranking never published / fail-open
    with patch.object(orb_session, "_fetch_intel_tiers_at_freeze", fetch):
        await orb_session._poll_intel_tiers_after_freeze([], "snap", session=sess)
    assert 1 <= fetch.await_count <= 25                 # bounded by the window


async def test_poll_stops_when_entries_close():
    sess = _sess()
    sess.new_entries_open = False
    fetch = AsyncMock(return_value={})
    with patch.object(orb_session, "_fetch_intel_tiers_at_freeze", fetch):
        await orb_session._poll_intel_tiers_after_freeze([], "snap", session=sess)
    fetch.assert_not_awaited()


async def test_consumer_bypasses_only_a_cached_miss(monkeypatch):
    consumer_cls = next(v for v in vars(ic).values()
                        if isinstance(v, type) and hasattr(v, "fetch_candidate_ranking"))
    c = consumer_cls.__new__(consumer_cls)
    monkeypatch.setattr(consumer_cls, "enabled", property(lambda self: True), raising=False)
    c._strategy_id = "ALT-ORB-01"
    get = AsyncMock(return_value={"items": []})
    c._get = get
    now = datetime.now(UTC)
    ic._cache.clear()
    ic._cache["ranking:snap"] = (now - timedelta(seconds=5), None)   # fresh cached miss
    await c.fetch_candidate_ranking("snap")                            # served from cache
    assert get.await_count == 0
    await c.fetch_candidate_ranking("snap", bypass_miss_cache=True)    # re-queried
    assert get.await_count == 1
    ic._cache["ranking:snap"] = (now, {"cached": "ranking"})           # cached hit
    assert await c.fetch_candidate_ranking("snap", bypass_miss_cache=True) == {"cached": "ranking"}
    assert get.await_count == 1                                        # hit still from cache
    ic._cache.clear()
