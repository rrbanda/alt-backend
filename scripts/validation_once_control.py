"""Local control-container commands. A review is never an executable receipt."""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime

from app.database import async_session_factory
from app.services import one_shot_validation as once


async def main(args):
    async with async_session_factory.begin() as db:
        if args.action == "review":
            return await once.review(
                db, args.desk, ceiling=args.ceiling, clock=lambda: datetime.now(UTC)
            )
        receipt = await once.accept(
            db, args.desk, json.load(sys.stdin), args.ref, args.uid, datetime.now(UTC)
        )
        return {"validationConsent": receipt}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("review", "accept"))
    p.add_argument("--desk", required=True)
    p.add_argument("--ceiling")
    p.add_argument("--ref")
    p.add_argument("--uid", type=int)
    print(json.dumps(asyncio.run(main(p.parse_args()))))
