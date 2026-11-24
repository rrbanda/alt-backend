"""Control-container entrypoint: review exact bytes or qualify one committed consent."""

import argparse
import asyncio
import json
from datetime import UTC, datetime

from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory
from app.research.decisions import digest
from app.services import pilot_pending as pending, standing_grant as grant


async def step(desk):
    async with async_session_factory() as db:
        await grant.require_control_login(db)
        refs = (
            await db.scalars(
                text("""select c.ref from pilot_pending_consents c
            left join standing_grants g on g.id=c.ref
            where c.scope=:s and c.desk=:d and c.native=:n and c.body->>'releaseImage'=:image
            and not exists(select 1 from pilot_pending_revocations v where v.ref=c.ref)
            and (g.disabled_at is null and
                (g.id is not null or clock_timestamp()<(c.body->>'activateBefore')::timestamptz))
            limit 2"""),
                {
                    "s": settings.gate_scope,
                    "d": desk,
                    "n": settings.MOMENTUM_VALIDATION_ACCOUNT_ID,
                    "image": settings.PAPER_EXECUTOR_IMAGE,
                },
            )
        ).all()
    if not refs:
        return {"state": "DISABLED"}
    if len(refs) != 1:
        raise ValueError("AMBIGUOUS_PENDING_AUTHORIZATION")
    return {"state": await pending.activate(refs[0]), "ref": refs[0]}


async def main(args):
    if args.command == "local-review":
        if args.activate_before:
            raise ValueError("LOCAL_PILOT_FIXED_VALIDITY")
        async with async_session_factory() as db:
            policy = await pending.review(db, args.desk, datetime.now(UTC), "infinity", local=True)
            return {"policy": policy, "ref": digest(policy)}
    if args.command == "review":
        if not args.activate_before:
            raise ValueError("OWNER_ACTIVATION_DEADLINE_REQUIRED")
        async with async_session_factory() as db:
            return await pending.review(db, args.desk, datetime.now(UTC), args.activate_before)
    if args.activate_before:
        raise ValueError("EXISTING_SIGNED_POLICY_ONLY")
    return await step(args.desk)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("review", "local-review", "tick"))
    parser.add_argument("--desk", required=True)
    parser.add_argument("--activate-before")
    print(json.dumps(asyncio.run(main(parser.parse_args()))))
