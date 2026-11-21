"""AR-004: independently committed critical evidence followed by a stop-only request."""

import asyncio
import hashlib
import sqlite3

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from app.config import settings
from app.models.alert import Alert
from app.services import incident_journal as journal


async def latch(ctx, reason, sessions):
    desk = ctx.terms["deskAccount"]
    try:
        await asyncio.to_thread(journal.record, ctx.scope, desk, ctx.leg_id, reason)
    except (OSError, sqlite3.Error):
        # Local write failed: handoff() is now inhibited for this process.
        # Try the independent Postgres witness before propagating the failure.
        key = hashlib.sha256((ctx.scope + ":" + ctx.leg_id + ":" + reason).encode()).hexdigest()
        await persist(sessions, key, desk, ctx.leg_id, reason)
        raise


async def flush(sessions):
    for key, desk, position, reason in await asyncio.to_thread(journal.records):
        await persist(sessions, key, desk, position, reason)


async def persist(sessions, key, desk, position, reason):
    async with sessions.begin() as db:
        await db.execute(
            insert(Alert)
            .values(
                id=key,
                scope=settings.gate_scope,
                account_id=desk,
                severity="CRITICAL",
                alert_type=reason,
                message="Standing Paper incident: reconcile before any handoff.",
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
    # The alert survives an abort or ambiguous COMMIT below.
    async with sessions.begin() as db:
        await db.execute(
            text("""insert into public.paper_executor_stops(alert_id,position_id)
            values(:a,:p) on conflict(alert_id) do nothing"""),
            dict(a=key, p=position),
        )
