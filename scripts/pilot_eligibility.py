"""Control-container entrypoint: review exact bytes or qualify one committed consent."""

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime

from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory
from app.research.decisions import digest
from app.services import pilot_pending as pending
from app.services import standing_grant as grant
from app.services.auto_ranked_pilot import VERSION


async def recovery_ref(db, args):
    """Exact prior grant and durable ENTRY claim; an unused consent owns no position."""
    refs = (
        await db.scalars(
            text("""select distinct g.id from standing_grants g
        join pilot_pending_consents c on c.ref=g.id and c.body=g.policy
        join momentum_run_positions p on p.scope=g.scope and p.account_id=g.desk
        and p.terms->'plan'->>'standingGrant'=g.id
        and p.terms->'plan'->>'automation'=:version
        and p.terms->'plan'->>'account'=g.native
        join momentum_writes w on w.position_id=p.id and w.command->>'kind'='ENTRY'
        where g.scope=:s and g.desk=:d and g.native=:n
        and g.policy->>'releaseImage'=:image and g.policy->>'automation'=:version
        and p.state not in ('CLOSED','ENTRY_SKIPPED') limit 2"""),
            args | {"version": VERSION},
        )
    ).all()
    if len(refs) > 1:
        raise ValueError("AMBIGUOUS_RECOVERY_GRANT")
    return refs[0] if refs else None


async def step(desk):
    args = {
        "s": settings.gate_scope,
        "d": desk,
        "n": settings.MOMENTUM_VALIDATION_ACCOUNT_ID,
        "image": settings.PAPER_EXECUTOR_IMAGE,
    }
    async with async_session_factory() as db:
        await grant.require_control_login(db)
        refs = (
            await db.scalars(
                text("""select c.ref from pilot_pending_consents c
            join paper_validation_epochs e on e.scope=c.scope and e.generation=c.generation
            left join standing_grants g on g.id=c.ref
            where c.scope=:s and c.desk=:d and c.native=:n and c.body->>'releaseImage'=:image
            and not exists(select 1 from pilot_pending_revocations v where v.ref=c.ref)
            and (g.disabled_at is null and
                (g.id is not null or clock_timestamp()<(c.body->>'activateBefore')::timestamptz))
            limit 2"""),
                args,
            )
        ).all()
        if not refs:
            paused = await db.scalar(
                text("""select exists(select 1 from pilot_pending_consents c
                join pilot_pending_revocations v using(ref)
                join paper_validation_epochs e on e.scope=c.scope and e.generation=c.generation
                where c.scope=:s and c.desk=:d and c.native=:n
                and c.body->>'releaseImage'=:image)"""),
                args,
            )
            result = {"state": "PAUSED" if paused else "DISABLED"}
            origin = await recovery_ref(db, args)
            if origin:
                result["recoveryRef"] = origin
            return result
    if len(refs) != 1:
        raise ValueError("AMBIGUOUS_PENDING_AUTHORIZATION")
    ref = refs[0]
    try:
        state = await pending.activate(ref)
    except ValueError as exc:
        reason = str(exc)
        if reason == "SPY_TERMINAL_CASH_RECONCILIATION_REQUIRED":
            # A historic protected read can explain why we are waiting, never
            # qualify the book. A later read failure takes precedence.
            async with async_session_factory() as db:
                waiting = await db.scalar(
                    text("""select exists(select 1 from spy_smoke_approval a
                    join lateral (select body,at from spy_smoke_events where ref=a.ref
                        and event like 'READ:%' order by at desc limit 1) r on true
                    where a.native=:n and a.body->>'scope'=:s and a.body->>'desk'=:d
                    and a.issuer='alt_paper_control' and r.body->>'state'='PROTECTED'
                    and r.body->'cashTied'='true'::jsonb
                    and r.body->>'owned'='1' and not exists(select 1 from spy_smoke_events i
                        where i.ref=a.ref and i.at>=r.at
                        and (i.event='HALT' or i.event like 'INCIDENT:%')))"""),
                    args,
                )
            if waiting:
                return {"state": "WAITING_FOR_SPY_EXIT", "reason": reason, "ref": ref}
        return {
            "state": "INCIDENT",
            "reason": reason
            if re.fullmatch("[A-Z0-9_]{1,100}", reason)
            else "QUALIFICATION_FAILED",
            "ref": ref,
        }
    return {"state": state, "ref": ref}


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
