"""Private ingestion entry point for a reviewed source stream. Reads JSON from stdin."""

import argparse
import asyncio
import sys
from datetime import date

from app.config import settings
from app.database import async_session_factory
from app.services.sec_feed import LIMIT, publish, register_universe


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("kind", choices=["universe", "batch"])
    p.add_argument("day", type=date.fromisoformat)
    p.add_argument("--source")
    args = p.parse_args()
    if (
        not settings.INSTALLATION_ID
        or settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT not in {"test", "paper"}
        or settings.BOT_MODE != "DISABLED"
    ):
        p.error("A scoped read-only paper installation is required")
    if args.kind == "batch" and not args.source:
        p.error("Supply the provider/source revision")
    data = sys.stdin.buffer.read(LIMIT + 1)
    async with async_session_factory.begin() as db:
        if args.kind == "universe":
            key = await register_universe(db, settings.gate_scope, "PAPER", args.day, data)
        else:
            key = await publish(db, settings.gate_scope, "PAPER", args.day, args.source, data)
    print(key)


if __name__ == "__main__":
    asyncio.run(main())
