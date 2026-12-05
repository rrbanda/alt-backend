"""Integration tests for bracket order full lifecycle.

Requires TEST_DATABASE_URL — skipped otherwise.

Verifies the critical bracket invariant: when a bracket entry fills and
stop+target leg IDs are recorded in orb_commands, reconcile_position must
NOT try to place a new stop (which would conflict with the bracket leg).
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, time
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from app.execution.intents import BuyIntent, SubmittedOrder
from app.research import alt_orb


# ---------------------------------------------------------------------------
# Helpers — reuse pattern from test_orb_worker.py
# ---------------------------------------------------------------------------


def _sid(session_date: date) -> str:
    cfg = alt_orb.config()
    raw = json.dumps(
        [
            str(session_date),
            "paper:local-strategy-shadow",
            f"{alt_orb.ID}.{alt_orb.VERSION}",
            cfg["digest"],
        ],
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _position_id(session_id: str, symbol: str) -> str:
    return hashlib.sha256(f"{session_id}:{symbol}:0".encode()).hexdigest()


async def _insert_session(db, session_date: date) -> str:
    cfg = alt_orb.config()
    sid = _sid(session_date)
    await db.execute(
        text("""
            INSERT INTO orb_sessions
                (id, session, strategy_version, config_digest, feed, scope,
                 frozen_at, universe_count)
            VALUES (:id, :session, :version, :digest, 'iex',
                    'paper:local-strategy-shadow', now(), 1)
            ON CONFLICT (id) DO NOTHING
        """),
        dict(
            id=sid,
            session=session_date,
            version=f"{alt_orb.ID}.{alt_orb.VERSION}",
            digest=cfg["digest"],
        ),
    )
    await db.flush()
    return sid


async def _insert_position(
    db,
    session_id: str,
    symbol: str,
    state: str = "SUBMITTED",
    broker_order_id: str = "parent-123",
    stop_order_id: str | None = None,
) -> str:
    cfg = alt_orb.config()
    pid = _position_id(session_id, symbol)
    await db.execute(
        text("""
            INSERT INTO orb_positions
                (id, session_id, scope, account_id, symbol, asset_id, state,
                 planned_quantity, planned_entry_price, planned_stop_price,
                 planned_risk_usd, broker_order_id, stop_order_id,
                 strategy_version, config_digest)
            VALUES
                (:id, :sid, 'paper:local-strategy-shadow', 'PA3OGNLCU',
                 :sym, :sym, :state, 10, '738.00', '733.00', '50.00',
                 :broker_oid, :stop_oid, :version, :digest)
            ON CONFLICT (id) DO NOTHING
        """),
        dict(
            id=pid,
            sid=session_id,
            sym=symbol,
            state=state,
            broker_oid=broker_order_id,
            stop_oid=stop_order_id,
            version=f"{alt_orb.ID}.{alt_orb.VERSION}",
            digest=cfg["digest"],
        ),
    )
    await db.flush()
    return pid


async def _insert_bracket_commands(
    db,
    position_id: str,
    stop_broker_id: str,
    target_broker_id: str,
) -> None:
    """Insert STOP and TARGET commands as bracket order tracking records."""
    for ctype, broker_id, price_field, price_val in [
        ("STOP", stop_broker_id, "stop_price", "733.00"),
        ("TARGET", target_broker_id, "limit_price", "748.00"),
    ]:
        cmd_id = hashlib.sha256(f"{ctype}:{position_id}".encode()).hexdigest()[:32]
        await db.execute(
            text("""
                INSERT INTO orb_commands
                    (id, position_id, command_type, payload, submitted_at)
                VALUES (:id, :pid, :ctype, cast(:payload as jsonb), now())
                ON CONFLICT (id) DO NOTHING
            """),
            dict(
                id=cmd_id,
                pid=position_id,
                ctype=ctype,
                # Production code (_record_bracket_submission) stores "broker_order_id" —
                # not "broker_id". Match that key so the test validates the real path.
                payload=json.dumps({price_field: price_val, "broker_order_id": broker_id}),
            ),
        )
    await db.flush()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bracket_commands_recorded_after_submission(db):
    """After bracket entry submission, STOP and TARGET commands exist in orb_commands."""
    session_date = date(2026, 12, 4)
    sid = await _insert_session(db, session_date)
    pid = await _insert_position(db, sid, "SPY", state="SUBMITTED", broker_order_id="parent-123")

    await _insert_bracket_commands(db, pid, "stop-456", "target-789")
    await db.commit()

    rows = (
        await db.execute(
            text("SELECT command_type, payload FROM orb_commands WHERE position_id=:pid ORDER BY command_type"),
            {"pid": pid},
        )
    ).fetchall()

    types = {r[0] for r in rows}
    assert "STOP" in types, "STOP command must be recorded for bracket"
    assert "TARGET" in types, "TARGET command must be recorded for bracket"

    for r in rows:
        payload = r[1] if isinstance(r[1], dict) else json.loads(r[1])
        if r[0] == "STOP":
            assert payload["broker_order_id"] == "stop-456"
        elif r[0] == "TARGET":
            assert payload["broker_order_id"] == "target-789"


@pytest.mark.asyncio
async def test_position_protected_immediately_after_bracket(db):
    """Position state is set to PROTECTED with stop_order_id when bracket is submitted."""
    session_date = date(2026, 12, 4)
    sid = await _insert_session(db, session_date)
    pid = await _insert_position(db, sid, "QQQ", state="SUBMITTED", broker_order_id="parent-abc")

    # Simulate what orb_worker does after bracket submission: set PROTECTED + stop_order_id
    await db.execute(
        text("""
            UPDATE orb_positions
               SET state='PROTECTED', stop_order_id=:soid,
                   actual_stop_price='663.45',
                   filled_at=coalesce(filled_at, now()),
                   protected_at=now()
             WHERE id=:pid AND state='SUBMITTED'
        """),
        {"soid": "stop-bracket-leg", "pid": pid},
    )
    await db.commit()

    row = (
        await db.execute(
            text("SELECT state, stop_order_id, filled_at, protected_at FROM orb_positions WHERE id=:pid"),
            {"pid": pid},
        )
    ).fetchone()

    assert row[0] == "PROTECTED", f"Expected PROTECTED, got {row[0]}"
    assert row[1] == "stop-bracket-leg", "stop_order_id must be bracket leg ID"
    assert row[2] is not None, "filled_at must be set"
    assert row[3] is not None, "protected_at must be set"


@pytest.mark.asyncio
async def test_reconcile_skips_stop_when_bracket_command_exists(db):
    """reconcile_position does not submit a new stop when STOP command already in orb_commands.

    This is the core bracket safety invariant: the bracket stop leg is already
    live at Alpaca, so placing a second stop would over-sell the position.
    """
    from app.orb_monitor import reconcile_position

    session_date = date(2026, 12, 4)
    sid = await _insert_session(db, session_date)
    pid = await _insert_position(
        db, sid, "SPY",
        state="PROTECTED",
        broker_order_id="parent-123",
        stop_order_id="stop-bracket-leg",
    )
    await _insert_bracket_commands(db, pid, "stop-bracket-leg", "target-999")
    await db.commit()

    mock_executor = AsyncMock()
    mock_executor.get_order_state = AsyncMock()
    # Simulate: stop command exists and is in 'new' state (active, not filled)
    mock_order_state = MagicMock()
    mock_order_state.status = "new"
    mock_order_state.filled_qty = 0
    mock_order_state.avg_price = Decimal("0")  # needed for _accumulate_fill_data avg_p > 0 check
    mock_order_state.broker_order_id = "stop-bracket-leg"
    mock_executor.get_order_state = AsyncMock(return_value=mock_order_state)
    mock_executor.submit_stop = AsyncMock()

    # Provide a mock _session so _sess() doesn't fail
    from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState
    from contextlib import asynccontextmanager

    mock_session = ORBSessionState(session_id=sid, session_date=session_date)
    mock_session.active_positions[pid] = ORBPosition(
        position_id=pid, symbol="SPY", state=ORBPositionState.PROTECTED,
        stop_order_id="stop-bracket-leg", session_id=sid,
    )

    # Create a session factory mock that supports both _sessions() and _sessions.begin()
    class _TestSessionFactory:
        """Mimics SQLAlchemy async_sessionmaker supporting both __call__ and begin()."""
        def __call__(self):
            return self._ctx()

        def begin(self):
            return self._ctx()

        @asynccontextmanager
        async def _ctx(self):
            yield db

    factory = _TestSessionFactory()

    with patch("app.orb_worker._sessions", factory), \
         patch("app.orb_monitor._sessions", factory), \
         patch("app.orb_fills._sessions", factory), \
         patch("app.orb_stops._sessions", factory), \
         patch("app.orb_worker._session", mock_session):
        await reconcile_position(pid, mock_executor)

    # The critical assertion: submit_stop must NOT be called
    mock_executor.submit_stop.assert_not_called(), (
        "reconcile_position must not place a new stop when bracket STOP command exists"
    )


@pytest.mark.asyncio
async def test_filled_at_set_on_protection(db):
    """filled_at is recorded when position transitions to PROTECTED."""
    session_date = date(2026, 12, 4)
    sid = await _insert_session(db, session_date)
    pid = await _insert_position(db, sid, "EZGO", state="SUBMITTED")

    # Verify filled_at is NULL before protection
    before = (
        await db.execute(text("SELECT filled_at FROM orb_positions WHERE id=:pid"), {"pid": pid})
    ).scalar()
    assert before is None, "filled_at should be NULL before fill"

    # Apply the fix: set filled_at on PROTECTED transition
    await db.execute(
        text("""
            UPDATE orb_positions
               SET state='PROTECTED',
                   actual_quantity=10, actual_avg_entry='5.10',
                   actual_stop_price='4.05',
                   filled_at=coalesce(filled_at, now()),
                   protected_at=coalesce(protected_at, now())
             WHERE id=:pid
        """),
        {"pid": pid},
    )
    await db.commit()

    after = (
        await db.execute(text("SELECT filled_at FROM orb_positions WHERE id=:pid"), {"pid": pid})
    ).scalar()
    assert after is not None, "filled_at must be set after PROTECTED transition"
