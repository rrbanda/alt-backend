"""Read-only paper broker principal: prepare verified opening evidence on due slots."""

import argparse
import asyncio

from app.config import settings
from app.database import async_session_factory
from app.services.opening_underwriter import cycle


async def run(once=False):
    if not settings.OPENING_EVIDENCE_PUBLIC_KEY or not settings.OPENING_EVIDENCE_DIR:
        return
    if (
        settings.ENVIRONMENT != "paper"
        or settings.TRADING_MODE != "PAPER"
        or settings.BOT_MODE != "DISABLED"
        or not settings.OWNER_SUBJECT
        or not settings.INSTALLATION_ID
    ):
        raise RuntimeError("Isolated read-only underwriting profile required")
    while True:
        await cycle(async_session_factory)
        if once:
            return
        await asyncio.sleep(settings.POSTFILL_POLL_SECONDS)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    asyncio.run(run(parser.parse_args().once))
