"""Record one expressly selected incident witness. No activation or broker writes."""

import argparse
import asyncio
from datetime import datetime

from app.config import settings
from app.database import async_session_factory
from app.services.pilot_incidents import record


async def main(args):
    async with async_session_factory.begin() as db:
        return await record(
            db,
            settings.gate_scope,
            args.desk,
            settings.MOMENTUM_VALIDATION_ACCOUNT_ID,
            args.ref,
            args.event,
            datetime.fromisoformat(args.at),
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("desk", "ref", "event", "at"):
        p.add_argument("--" + k, required=True)
    print(asyncio.run(main(p.parse_args())))
