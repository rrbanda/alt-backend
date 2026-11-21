"""Prepare or authorize one protected, funded Alpaca Paper conformance ticket."""

import argparse
import asyncio
import json
import sys
from decimal import Decimal

from app.auth import User
from app.config import settings
from app.database import async_session_factory
from app.services import protected_test as probe
from app.services.ticket_service import canonical_manifest


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="action", required=True)
    p = cmds.add_parser("prepare")
    for arg in ["account", "asset", "symbol", "limit", "stop", "fee"]:
        p.add_argument(arg)
    p = cmds.add_parser("authorize", help="Read the exact preview bytes on stdin")
    p.add_argument("key_id")
    p.add_argument("signature")
    args = parser.parse_args()
    probe.guard()
    user = User(settings.OWNER_SUBJECT, None, settings.gate_scope)
    async with async_session_factory.begin() as db:
        if args.action == "prepare":
            ticket, leg = await probe.prepare(
                db,
                user,
                args.account,
                args.asset,
                args.symbol,
                Decimal(args.limit),
                Decimal(args.stop),
                Decimal(args.fee),
            )
            sys.stdout.buffer.write(canonical_manifest(ticket, [leg]))
        else:
            raw = sys.stdin.buffer.read(32769)
            result = await probe.authorize_manifest(db, user, raw, args.key_id, args.signature)
    if args.action == "authorize":
        print(json.dumps(dict(ticketId=result, state="PENDING")))


if __name__ == "__main__":
    asyncio.run(main())
