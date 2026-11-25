"""Capture the dated original's close check on a separately provisioned receipt login."""

import argparse
import asyncio
from datetime import datetime, UTC, timedelta

from app.database import async_session_factory
from app.services.mechanical_receipts import capture, context, paper


async def scheduled(original):
    async with async_session_factory() as db:
        ctx = await context(db, original, "PREFLIGHT")
    start = paper.stamp(ctx["nextOpening"]) - timedelta(minutes=5)
    delay = (start - datetime.now(UTC)).total_seconds()
    if delay > 0:
        await asyncio.sleep(delay)
    return await capture(original, "PREFLIGHT")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", help="exact immutable original ticket digest")
    parser.add_argument("--wait-for-preflight", action="store_true")
    args = parser.parse_args()
    # The reference identifies a result (including BLOCKED); it is not an approval.
    print(
        asyncio.run(
            scheduled(args.original) if args.wait_for_preflight else capture(args.original, "CLOSE")
        )
    )


if __name__ == "__main__":
    main()
