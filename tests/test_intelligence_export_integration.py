"""Integration tests for intelligence-export using real asyncpg + test PostgreSQL.

Requires orb-test-pg running on 127.0.0.1:15432 with seeded test data
(test-session-01 with 3 frozen candidates).
"""
import hashlib
import json
import os

import pytest

TEST_DB = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://orbtest:orbtest-only@127.0.0.1:15432/orb_test",
)
SESSION_ID = "test-session-01"


def _snap_id(*parts):
    payload = json.dumps(list(parts), separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


@pytest.mark.asyncio
async def test_candidate_query_uses_correct_columns():
    """Verify SQL uses atr14 and finalized_at IS NOT NULL (not atr_14 or static_eligible)."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(TEST_DB)
    async with engine.connect() as conn:
        result = await conn.execute(
            text("""
                SELECT symbol, rvol_rank, or_open, or_high, or_low, or_close,
                       or_volume, rvol, atr14, is_bullish, finalized_at
                FROM orb_opening_ranges
                WHERE session_id = :sid AND finalized_at IS NOT NULL
                ORDER BY rvol_rank NULLS LAST
            """),
            {"sid": SESSION_ID},
        )
        rows = result.fetchall()
        assert len(rows) == 3, f"Expected 3 frozen candidates, got {len(rows)}"
        for r in rows:
            assert r.atr14 is not None, "atr14 must be present"
            assert r.is_bullish is not None, "is_bullish must be present"
            assert r.finalized_at is not None
    await engine.dispose()


@pytest.mark.asyncio
async def test_session_query():
    """Verify session query returns expected data."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(TEST_DB)
    async with engine.connect() as conn:
        result = await conn.execute(
            text("""
                SELECT id, session, strategy_version, config_digest, feed, scope, frozen_at
                FROM orb_sessions WHERE id = :sid
            """),
            {"sid": SESSION_ID},
        )
        row = result.fetchone()
        assert row is not None
        assert str(row.session) == "2026-11-28"
        assert row.frozen_at is not None
    await engine.dispose()


@pytest.mark.asyncio
async def test_snapshot_id_deterministic():
    """Snapshot IDs are deterministic from content."""
    id1 = _snap_id("CANDIDATES", SESSION_ID, "2026-11-28T14:35:00+00:00", "test-config-digest-abc123")
    id2 = _snap_id("CANDIDATES", SESSION_ID, "2026-11-28T14:35:00+00:00", "test-config-digest-abc123")
    assert id1 == id2
    assert len(id1) == 64  # SHA-256 hex

    id3 = _snap_id("CANDIDATES", SESSION_ID, "2026-11-28T14:36:00+00:00", "test-config-digest-abc123")
    assert id1 != id3

    # SESSION vs CANDIDATES with same inputs differ
    sess_id = _snap_id("SESSION", SESSION_ID, "2026-11-28", "test-config-digest-abc123")
    assert sess_id != id1


@pytest.mark.asyncio
async def test_candidate_count_matches_session():
    """Candidate count in orb_opening_ranges matches orb_sessions.candidate_count."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(TEST_DB)
    async with engine.connect() as conn:
        session_count = await conn.scalar(
            text("SELECT candidate_count FROM orb_sessions WHERE id=:sid"), {"sid": SESSION_ID}
        )
        actual_count = await conn.scalar(
            text("SELECT COUNT(*) FROM orb_opening_ranges WHERE session_id=:sid AND finalized_at IS NOT NULL"),
            {"sid": SESSION_ID},
        )
        assert session_count == actual_count, f"Session says {session_count} but found {actual_count}"
    await engine.dispose()


@pytest.mark.asyncio
async def test_no_static_eligible_column():
    """Confirm static_eligible column does NOT exist — query must not reference it."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(TEST_DB)
    async with engine.connect() as conn:
        cols = await conn.execute(
            text("SELECT column_name FROM information_schema.columns WHERE table_name='orb_opening_ranges' AND table_schema='public'")
        )
        col_names = {r[0] for r in cols.fetchall()}
        assert "static_eligible" not in col_names, "static_eligible must not exist"
        assert "atr14" in col_names, "atr14 must exist"
        assert "is_bullish" in col_names, "is_bullish must exist"
        assert "atr_14" not in col_names, "atr_14 must not exist"
    await engine.dispose()
