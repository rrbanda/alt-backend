"""Run the isolated Alpaca Paper entry/protection worker; no client-facing write API."""

import argparse
import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import select

from app.brokers import postfill
from app.config import settings
from app.database import async_session_factory
from app.models.protection import ManagedEntry
from app.services import postfill_engine as engine
from app.services.opening_jobs import consume_one


async def cycle(*, sessions=async_session_factory):
    """Reconcile exposure before funding or dispatching one new opening."""
    postfill.enabled()
    if not settings.OWNER_SUBJECT or not settings.INSTALLATION_ID:
        raise RuntimeError("Configure installation and owner")
    async with sessions() as db:
        existing = (
            await db.scalars(
                select(ManagedEntry.leg_id)
                .where(
                    ManagedEntry.scope == settings.gate_scope,
                    ManagedEntry.state.not_in(["PENDING", "EXPIRED_UNSENT"]),
                )
                .order_by(ManagedEntry.leg_id)
            )
        ).all()
    failed = False
    for leg in existing:
        try:
            await engine.reconcile(leg, sessions=sessions)
        except Exception:
            failed = True
            logging.exception("Managed reconciliation failed")
            async with sessions.begin() as db:
                e = await db.get(ManagedEntry, leg)
                await engine.incident(db, e, "RECONCILIATION_CYCLE_FAILED")
    if failed:
        return
    if not settings.INSTALLATION_ID.startswith("paper-conformance-"):
        async with sessions.begin() as db:
            await consume_one(db, datetime.now(UTC))
    async with sessions() as db:
        pending = (
            await db.scalars(
                select(ManagedEntry.leg_id)
                .where(ManagedEntry.scope == settings.gate_scope, ManagedEntry.state == "PENDING")
                .order_by(ManagedEntry.leg_id)
            )
        ).all()
    for leg in pending:
        if await engine.start_entry(leg, sessions=sessions):
            break  # next cycle must observe this attempt before adding exposure


async def run(once=False):
    if not settings.POSTFILL_PAPER_ENABLED:
        logging.info("Paper gateway disabled by deployment configuration")
        return

    async def reconciliation():
        while True:
            await cycle()
            if once:
                return
            await asyncio.sleep(settings.POSTFILL_POLL_SECONDS)

    from app import day_funding_worker

    enabled = not settings.INSTALLATION_ID.startswith("paper-conformance-")
    if enabled:
        await asyncio.gather(
            reconciliation(), day_funding_worker.one() if once else day_funding_worker.run()
        )
    else:
        await reconciliation()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    asyncio.run(run(parser.parse_args().once))
