"""Owner controls for ALT-ORB-01: pause / resume / kill, audited (alt-agi spec 0001, K1).

The transitions act on the existing kill switch (orb_controls, read by the worker before
every entry and in its 15-second risk monitor) and append one orb_control_events row per
request, applied or refused:

  pause    entries_halted=true: no new entries; stops and exits keep working.
  kill     entries_halted=true, flatten_requested=true: block entries and liquidate every
           ORB position. Within a session the worker stays closed for entries after a kill
           even if resumed; the next session starts clean.
  resume   clears both flags. Refused (FLATTEN_IN_PROGRESS) while a kill is still
           liquidating, i.e. flatten_requested is set and ORB positions are still open.
  go_live  always refused (GO_LIVE_DISABLED) and audited. Live execution is not a runtime
           action: it would take the owner's explicit decision, a separately signed image
           and a deploy. This module can never move money outside the paper account.

Transport: a command run inside the orb-worker container by alt-infra's gated executor
(on the owner's approval card), never by an agent:

  podman exec orb-worker-orb-worker python -m app.orb_control pause \\
      --actor owner --card CARD-123 --reason "earnings week"

It connects as alt_paper_control (UPDATE on orb_controls, INSERT on the audit table; the
role shares the executor's password, which the worker container already holds). Prints one
JSON object and exits 0 when applied, 3 when refused, 2 on bad input, 1 on error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

ACTIONS = ("pause", "resume", "kill", "go_live")
CONTROL_ROLE = "alt_paper_control"
SECRET_DIR = Path("/run/secrets")
DB_SECRET_FILES = ("db_login", "db_admin", "alpharadar-basic-observe-postgres-password")
OPEN_STATES = ("RESERVED", "SUBMITTED", "PROTECTED", "RECOVERING", "EXITING")


@dataclass(frozen=True)
class ControlResult:
    action: str
    outcome: str                      # applied | refused
    refusal: str | None
    before: dict[str, Any]
    after: dict[str, Any]
    open_positions: int
    event_id: int
    note: str = ""


def _state(row: Any) -> dict[str, Any]:
    return {"entries_halted": bool(row["entries_halted"]),
            "flatten_requested": bool(row["flatten_requested"]),
            "reason": row["reason"]}


def _target(action: str, before: dict[str, Any], open_positions: int,
            reason: str) -> tuple[dict[str, Any], str | None]:
    """(state after, refusal). Pure: the whole policy lives here."""
    if action == "go_live":
        return before, "GO_LIVE_DISABLED"
    if action == "pause":
        return {"entries_halted": True, "flatten_requested": before["flatten_requested"],
                "reason": reason}, None
    if action == "kill":
        return {"entries_halted": True, "flatten_requested": True, "reason": reason}, None
    if before["flatten_requested"] and open_positions > 0:
        return before, "FLATTEN_IN_PROGRESS"
    return {"entries_halted": False, "flatten_requested": False, "reason": None}, None


async def apply_control(engine: AsyncEngine, action: str, *, actor: str, reason: str,
                        card_id: str | None = None) -> ControlResult:
    """Apply one transition atomically (row lock on orb_controls) and audit it."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    if not actor.strip() or not reason.strip():
        raise ValueError("actor and reason are required")
    async with engine.begin() as db:
        row = (await db.execute(text(
            "SELECT entries_halted, flatten_requested, reason FROM orb_controls "
            "WHERE id='global' FOR UPDATE"))).mappings().one_or_none()
        if row is None:
            raise RuntimeError("KILL_SWITCH_ROW_MISSING")
        before = _state(row)
        open_positions = int(await db.scalar(text(
            "SELECT count(*) FROM orb_positions WHERE state = ANY(:s)"),
            {"s": list(OPEN_STATES)}) or 0)
        after, refusal = _target(action, before, open_positions, reason)
        if refusal is None:
            await db.execute(text(
                "UPDATE orb_controls SET entries_halted=:h, flatten_requested=:f, reason=:r, "
                "updated_by=:a, updated_at=now() WHERE id='global'"),
                {"h": after["entries_halted"], "f": after["flatten_requested"],
                 "r": after["reason"], "a": actor})
        event_id = int(await db.scalar(text(
            "INSERT INTO orb_control_events (action, outcome, refusal, actor, card_id, reason,"
            " before, after) VALUES (:act, :out, :ref, :actor, :card, :reason,"
            " CAST(:before AS jsonb), CAST(:after AS jsonb)) RETURNING id"),
            {"act": action, "out": "refused" if refusal else "applied", "ref": refusal,
             "actor": actor, "card": card_id, "reason": reason,
             "before": json.dumps(before), "after": json.dumps(after)}))
    note = ""
    if action == "resume" and refusal is None and before["flatten_requested"]:
        note = ("entries stay closed for the rest of this session after a kill; "
                "next session starts clean")
    return ControlResult(action, "refused" if refusal else "applied", refusal, before, after,
                         open_positions, event_id, note)


async def control_status(engine: AsyncEngine, limit: int = 20) -> dict[str, Any]:
    async with engine.connect() as db:
        row = (await db.execute(text(
            "SELECT entries_halted, flatten_requested, reason, updated_by, updated_at "
            "FROM orb_controls WHERE id='global'"))).mappings().one_or_none()
        events = (await db.execute(text(
            "SELECT id, created_at, action, outcome, refusal, actor, card_id, reason "
            "FROM orb_control_events ORDER BY id DESC LIMIT :n"), {"n": limit})).mappings().all()
    return {"state": None if row is None else {**_state(row), "updated_by": row["updated_by"],
                                               "updated_at": str(row["updated_at"])},
            "events": [{**dict(e), "created_at": str(e["created_at"])} for e in events]}


def _db_password() -> str:
    pw = os.environ.get("POSTGRES_PASSWORD", "")
    if pw:
        return pw
    for name in DB_SECRET_FILES:
        p = SECRET_DIR / name
        if p.is_file() and (v := p.read_text().strip()):
            return v
    raise RuntimeError("no database password (POSTGRES_PASSWORD or /run/secrets/db_login)")


def control_engine() -> AsyncEngine:
    from app.config import settings  # noqa: PLC0415

    url = URL.create("postgresql+asyncpg", username=CONTROL_ROLE, password=_db_password(),
                     host=settings.POSTGRES_HOST, port=settings.POSTGRES_PORT,
                     database=settings.POSTGRES_DB)
    return create_async_engine(url, pool_size=1)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m app.orb_control",
                                 description=(__doc__ or "").split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status", help="current kill-switch state and recent audit events")
    st.add_argument("--limit", type=int, default=20)
    for name in ("pause", "resume", "kill", "go-live"):
        p = sub.add_parser(name)
        p.add_argument("--actor", required=True, help="who approved (the owner's identity)")
        p.add_argument("--reason", required=True)
        p.add_argument("--card", default=None, help="approval card id")
    return ap


async def _run(args: argparse.Namespace, engine: AsyncEngine) -> int:
    try:
        if args.cmd == "status":
            print(json.dumps(await control_status(engine, args.limit), sort_keys=True))
            return 0
        res = await apply_control(engine, args.cmd.replace("-", "_"), actor=args.actor,
                                  reason=args.reason, card_id=args.card)
        print(json.dumps(asdict(res), sort_keys=True))
        return 0 if res.outcome == "applied" else 3
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(_run(args, control_engine()))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — CLI boundary: report and exit non-zero
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
