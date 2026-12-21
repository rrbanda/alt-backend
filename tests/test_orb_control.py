"""Owner controls (app/orb_control.py): the transition policy, and the real statements
against PostgreSQL (TEST_DATABASE_URL; skipped without it) — every request is audited,
go_live is always refused, resume is refused while a kill is still liquidating."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from app import orb_control
from app.orb_control import _target, apply_control, control_status

OFF = {"entries_halted": False, "flatten_requested": False, "reason": None}
KILLED = {"entries_halted": True, "flatten_requested": True, "reason": "k"}


# ── policy (pure) ─────────────────────────────────────────────────────────────

def test_pause_blocks_entries_only() -> None:
    assert _target("pause", OFF, 0, "r") == (
        {"entries_halted": True, "flatten_requested": False, "reason": "r"}, None)


def test_pause_never_cancels_a_running_kill() -> None:
    after, refusal = _target("pause", KILLED, 2, "r")
    assert refusal is None and after["flatten_requested"] is True


def test_kill_is_flat_and_halt() -> None:
    assert _target("kill", OFF, 3, "r") == (
        {"entries_halted": True, "flatten_requested": True, "reason": "r"}, None)


@pytest.mark.parametrize("state", [OFF, KILLED])
@pytest.mark.parametrize("open_positions", [0, 4])
def test_go_live_is_always_refused(state: dict, open_positions: int) -> None:
    assert _target("go_live", state, open_positions, "r") == (state, "GO_LIVE_DISABLED")


def test_resume_refused_while_kill_is_liquidating() -> None:
    assert _target("resume", KILLED, 1, "r") == (KILLED, "FLATTEN_IN_PROGRESS")


def test_resume_after_pause_or_completed_kill() -> None:
    paused = {"entries_halted": True, "flatten_requested": False, "reason": "p"}
    assert _target("resume", paused, 5, "r") == (OFF, None)   # positions fine when only paused
    assert _target("resume", KILLED, 0, "r") == (OFF, None)


def test_cli_rejects_unknown_action_and_requires_actor() -> None:
    with pytest.raises(SystemExit):
        orb_control.main(["go-big", "--actor", "a", "--reason", "r"])
    with pytest.raises(SystemExit):
        orb_control.main(["pause", "--reason", "r"])


def test_password_from_secret_file(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.setattr(orb_control, "SECRET_DIR", tmp_path)
    (tmp_path / "db_login").write_text("pw\n")
    assert orb_control._db_password() == "pw"


# ── real PostgreSQL ───────────────────────────────────────────────────────────

pg = pytest.mark.asyncio


async def _reset(engine) -> None:
    async with engine.begin() as cx:
        await cx.execute(text("UPDATE orb_controls SET entries_halted=false, "
                              "flatten_requested=false, reason=NULL WHERE id='global'"))


async def _open_position(engine) -> None:
    sid, pid = uuid.uuid4().hex, uuid.uuid4().hex
    async with engine.begin() as cx:
        await cx.execute(text(
            "INSERT INTO orb_sessions (id, session, strategy_version, config_digest, feed, scope)"
            " VALUES (:sid, DATE '2030-01-03', 'v', 'd', 'iex', 'paper')"), {"sid": sid})
        await cx.execute(text(
            "INSERT INTO orb_positions (id, session_id, scope, account_id, symbol, asset_id, state,"
            " planned_quantity, planned_entry_price, planned_stop_price, planned_risk_usd,"
            " strategy_version, config_digest) VALUES (:pid, :sid, 'paper', 'a', 'ZZCT', 'x',"
            " 'PROTECTED', 10, 20, 19, 10, 'v', 'd')"), {"pid": pid, "sid": sid})


async def _controls(engine) -> dict:
    async with engine.connect() as cx:
        row = (await cx.execute(text(
            "SELECT entries_halted, flatten_requested, reason, updated_by FROM orb_controls"
        ))).mappings().one()
    return dict(row)


@pg
async def test_kill_then_resume_is_refused_while_positions_open_and_all_audited(engine) -> None:
    await _reset(engine)
    await _open_position(engine)
    k = await apply_control(engine, "kill", actor="owner", reason="test kill", card_id="C1")
    assert k.outcome == "applied" and k.open_positions >= 1
    assert await _controls(engine) == {"entries_halted": True, "flatten_requested": True,
                                       "reason": "test kill", "updated_by": "owner"}
    r = await apply_control(engine, "resume", actor="owner", reason="too early", card_id="C2")
    assert (r.outcome, r.refusal) == ("refused", "FLATTEN_IN_PROGRESS")
    assert (await _controls(engine))["flatten_requested"] is True   # unchanged
    g = await apply_control(engine, "go_live", actor="owner", reason="nope")
    assert (g.outcome, g.refusal) == ("refused", "GO_LIVE_DISABLED")
    async with engine.connect() as cx:
        rows = (await cx.execute(text(
            "SELECT action, outcome, refusal, card_id, before, after FROM orb_control_events"
            " WHERE id = ANY(:ids) ORDER BY id"), {"ids": [k.event_id, r.event_id, g.event_id]}
        )).mappings().all()
    assert [(x["action"], x["outcome"], x["refusal"], x["card_id"]) for x in rows] == [
        ("kill", "applied", None, "C1"), ("resume", "refused", "FLATTEN_IN_PROGRESS", "C2"),
        ("go_live", "refused", "GO_LIVE_DISABLED", None)]
    assert rows[0]["before"]["flatten_requested"] is False
    assert rows[0]["after"]["flatten_requested"] is True
    status = await control_status(engine, limit=3)
    assert status["state"]["flatten_requested"] is True
    assert [e["id"] for e in status["events"]] == [g.event_id, r.event_id, k.event_id]
    json.dumps(status)  # serialisable for the CLI


@pg
async def test_pause_and_resume(engine) -> None:
    await _reset(engine)
    p = await apply_control(engine, "pause", actor="owner", reason="earnings")
    assert p.outcome == "applied" and (await _controls(engine))["entries_halted"] is True
    r = await apply_control(engine, "resume", actor="owner", reason="done")
    assert r.outcome == "applied" and r.note == ""
    c = await _controls(engine)
    assert c["entries_halted"] is False and c["flatten_requested"] is False


@pg
async def test_audit_rejects_an_inconsistent_row(engine) -> None:
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(IntegrityError):
        async with engine.begin() as cx:
            await cx.execute(text(
                "INSERT INTO orb_control_events (action, outcome, refusal, actor, reason, before,"
                " after) VALUES ('pause', 'refused', NULL, 'a', 'r', '{}', '{}')"))
