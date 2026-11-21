"""Scheduled strategy runner; start separately from API replicas."""

import argparse
import asyncio
import logging
from datetime import UTC, datetime

from app.config import settings
from app.database import async_session_factory
from app.services.activations import process_one
from app.services.opening_jobs import consume_one
from app.services.scheduled_intake import refresh_sec


async def run(once=False):
    if (
        not settings.OWNER_SUBJECT
        or not settings.INSTALLATION_ID
        or settings.TRADING_MODE != "PAPER"
    ):
        raise RuntimeError("Configure the paper deployment and owner")
    while True:
        try:
            async with async_session_factory.begin() as db:
                if await consume_one(db, datetime.now(UTC), expired_only=True):
                    continue
            try:
                await refresh_sec(async_session_factory, datetime.now(UTC))
            except Exception:
                logging.exception("SEC source intake failed")
            async with async_session_factory.begin() as db:
                did_work = await process_one(db, datetime.now(UTC))
        except Exception:
            if once:
                raise
            logging.exception("Strategy worker transaction rolled back")
            did_work = False
        if not did_work:
            if once:
                return
            await asyncio.sleep(settings.STRATEGY_POLL_SECONDS)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--once", action="store_true", help="Drain currently due work and exit")
    asyncio.run(run(p.parse_args().once))
