"""Entry TTL vs the entry cutoff.

A resting entry (the 600 s retest TTL) submitted shortly before the entry cutoff must not
stay live and fill after it: the unfilled-cancel is capped at the cutoff, and an entry
with less than ENTRY_CUTOFF_MIN_TTL_SECONDS left is refused (ENTRY_CUTOFF_TOO_CLOSE).
Synthetic symbols and amounts only.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import orb_entry, orb_signal
from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState
from app.research import alt_orb

RETEST_TTL = int(alt_orb.RULE_MANIFEST["entry_retest_ttl_seconds"][0])
ENTRY_TTL = int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
B = alt_orb.BASE_RULES
CUTOFF_MIN = int(alt_orb.RULE_MANIFEST["entry_cutoff_min_before_close"][0])

# A regular close (16:00 ET = 21:00 UTC in winter) and an early close (13:00 ET).
REGULAR_CLOSE = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
EARLY_CLOSE = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)


def _cutoff(close: datetime) -> datetime:
    return close - timedelta(minutes=CUTOFF_MIN)


# ── pure helpers ─────────────────────────────────────────────────────────────


def test_retest_ttl_capped_at_cutoff():
    now = _cutoff(REGULAR_CLOSE) - timedelta(seconds=120)
    assert orb_signal.effective_entry_ttl(RETEST_TTL, now, REGULAR_CLOSE, B) == 120


def test_ttl_unchanged_when_cutoff_far():
    now = _cutoff(REGULAR_CLOSE) - timedelta(hours=2)
    assert orb_signal.effective_entry_ttl(RETEST_TTL, now, REGULAR_CLOSE, B) == RETEST_TTL
    assert orb_signal.effective_entry_ttl(ENTRY_TTL, now, REGULAR_CLOSE, B) == ENTRY_TTL
    assert not orb_signal.entry_cutoff_too_close(now, REGULAR_CLOSE, B)


def test_ttl_unchanged_without_schedule():
    assert orb_signal.effective_entry_ttl(RETEST_TTL, datetime.now(UTC), None, B) == RETEST_TTL


def test_ttl_never_negative_past_cutoff():
    now = _cutoff(REGULAR_CLOSE) + timedelta(seconds=30)
    assert orb_signal.effective_entry_ttl(RETEST_TTL, now, REGULAR_CLOSE, B) == 0


def test_ttl_rounds_down_so_cancel_is_never_after_cutoff():
    now = _cutoff(REGULAR_CLOSE) - timedelta(seconds=90, milliseconds=900)
    ttl = orb_signal.effective_entry_ttl(RETEST_TTL, now, REGULAR_CLOSE, B)
    assert ttl == 90
    assert now + timedelta(seconds=ttl) <= _cutoff(REGULAR_CLOSE)


def test_early_close_day_caps_against_early_cutoff():
    # 12:25 ET on an early-close day: 5 min before the 12:30 cutoff, hours before 15:30.
    now = _cutoff(EARLY_CLOSE) - timedelta(minutes=5)
    assert orb_signal.effective_entry_ttl(RETEST_TTL, now, EARLY_CLOSE, B) == 300
    # The same wall-clock time on a regular day is far from the cutoff.
    regular_same_time = now.replace(day=REGULAR_CLOSE.day, month=REGULAR_CLOSE.month)
    assert orb_signal.effective_entry_ttl(RETEST_TTL, regular_same_time, REGULAR_CLOSE, B) == RETEST_TTL


def test_too_close_inside_epsilon():
    eps = orb_signal.ENTRY_CUTOFF_MIN_TTL_SECONDS
    cutoff = _cutoff(REGULAR_CLOSE)
    assert orb_signal.entry_cutoff_too_close(cutoff - timedelta(seconds=eps - 1), REGULAR_CLOSE, B)
    assert not orb_signal.entry_cutoff_too_close(cutoff - timedelta(seconds=eps), REGULAR_CLOSE, B)
    assert orb_signal.entry_cutoff_too_close(cutoff, REGULAR_CLOSE, B)


# ── _cancel_if_unfilled applies the cap on every scheduling path ────────────


def _sess_with(close: datetime | None) -> ORBSessionState:
    s = ORBSessionState(session_id="sid-x", session_date=date(2026, 12, 15))
    s.session_close = close
    s.active_positions["p1"] = ORBPosition(
        position_id="p1", symbol="ZZZT", state=ORBPositionState.SUBMITTED, session_id="sid-x"
    )
    return s


@pytest.mark.asyncio
async def test_cancel_if_unfilled_sleeps_only_until_cutoff():
    sess = _sess_with(REGULAR_CLOSE)
    fake_now = _cutoff(REGULAR_CLOSE) - timedelta(seconds=200)
    sleep = AsyncMock()
    with patch.object(orb_entry, "datetime") as dt, \
         patch.object(orb_entry.asyncio, "sleep", sleep), \
         patch.object(orb_entry, "_poll_cancel_until_terminal", AsyncMock()):
        dt.now.return_value = fake_now
        await orb_entry._cancel_if_unfilled(
            "p1", "b1", "ZZZT", AsyncMock(), ttl=RETEST_TTL, session=sess
        )
    sleep.assert_awaited_once_with(200)


@pytest.mark.asyncio
async def test_cancel_if_unfilled_unchanged_when_far():
    sess = _sess_with(REGULAR_CLOSE)
    fake_now = _cutoff(REGULAR_CLOSE) - timedelta(hours=3)
    sleep = AsyncMock()
    with patch.object(orb_entry, "datetime") as dt, \
         patch.object(orb_entry.asyncio, "sleep", sleep), \
         patch.object(orb_entry, "_poll_cancel_until_terminal", AsyncMock()):
        dt.now.return_value = fake_now
        await orb_entry._cancel_if_unfilled(
            "p1", "b1", "ZZZT", AsyncMock(), ttl=RETEST_TTL, session=sess
        )
    sleep.assert_awaited_once_with(RETEST_TTL)


# ── process_breakout_signal refuses an entry inside the epsilon ─────────────


def _db_factory():
    db = MagicMock()
    db.execute = AsyncMock()
    db.scalar = AsyncMock(return_value=None)  # no existing position row

    class _F:
        @asynccontextmanager
        async def begin(self):
            yield db

    return _F(), db


@pytest.mark.asyncio
async def test_process_breakout_refuses_entry_inside_cutoff_epsilon():
    sess = _sess_with(REGULAR_CLOSE)
    sess.active_positions.clear()
    factory, _db = _db_factory()
    cand = {
        "symbol": "ZZZT",
        "entry_limit": Decimal("50.10"),
        "or_high": Decimal("50.00"),
        "stop_reference": Decimal("49.00"),
    }
    fake_now = _cutoff(REGULAR_CLOSE) - timedelta(seconds=3)
    alloc = AsyncMock()
    with patch.object(orb_entry, "_sessions", factory), \
         patch.object(orb_entry, "datetime") as dt, \
         patch.object(orb_entry, "_check_symbol_exclusion", AsyncMock(return_value=True)), \
         patch.object(orb_entry, "_check_entry_preconditions", return_value=None), \
         patch.object(orb_entry, "check_entry_allowed", AsyncMock(return_value=None)), \
         patch.object(orb_entry, "_fetch_and_classify_quote",
                      AsyncMock(return_value=(True, "limit", Decimal("50.30")))), \
         patch.object(orb_entry, "_compute_entry_allocation", alloc), \
         patch.object(orb_entry, "_persist_signal_rejection", AsyncMock()) as rej:
        dt.now.return_value = fake_now
        await orb_entry.process_breakout_signal(
            "sid-x", cand, Decimal("50.05"), fake_now, fake_now,
            MagicMock(), AsyncMock(), REGULAR_CLOSE, fake_now, session=sess,
        )
    assert rej.call_args[0][-1] == "ENTRY_CUTOFF_TOO_CLOSE"
    alloc.assert_not_awaited()  # never sized, inserted or submitted
