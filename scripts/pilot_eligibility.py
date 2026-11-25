"""Control-container entrypoint: review exact bytes or qualify one committed consent."""

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime

import httpx
from fastapi import HTTPException
from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory
from app.research.decisions import digest
from app.services import pilot_pending as pending
from app.services import standing_grant as grant
from app.services.auto_ranked_pilot import VERSION
from app.services.pilot_incidents import witness


def unavailable(exc):
    return (
        isinstance(exc, (httpx.TransportError, TimeoutError))
        or isinstance(exc, HTTPException)
        and exc.detail == {"error": "ALPACA_READ_TRANSPORT_UNAVAILABLE"}
        or isinstance(exc, ValueError)
        and str(exc) in ("PAPER_GET_UNVERIFIED", "BROKER_WITNESS_STALE")
    )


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
    if not refs and await db.scalar(
        text("select to_regclass('public.validation_once_attempts') is not null")
    ):
        refs = (
            await db.scalars(
                text("""select c.ref from validation_once_reviews r join
            validation_once_consents c using(ref,native) join validation_once_attempts t using(ref)
            join momentum_run_positions p on p.id=c.ref
            where r.native=:n and r.scope=:s and r.desk=:d and r.body->>'image'=:image
            and p.state not in ('CLOSED','ENTRY_SKIPPED') and p.terms->'plan'->>'validationConsent'=c.ref
            and exists(select from momentum_writes w where w.position_id=p.id and w.id=t.client
            and w.command->>'kind'='ENTRY')"""),
                args,
            )
        ).all()
    if len(refs) > 1:
        raise ValueError("AMBIGUOUS_RECOVERY_GRANT")
    return refs[0] if refs else None


async def retry_witness(db, args, desk):
    for delay in (0, 1, 2):
        if delay:
            await asyncio.sleep(delay)
        try:
            return await witness(db, args["s"], desk, args["n"])
        except (ValueError, HTTPException, httpx.TransportError, TimeoutError) as exc:
            if delay == 2 or not unavailable(exc):
                raise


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
        async with async_session_factory.begin() as db:
            # Only for V2: one exact transport timeout per tick, with the
            # existing full independent exposure witness. Never clear a
            # broker inconsistency, protection failure or ambiguous order.
            event = (
                (
                    await db.execute(
                        text("""select a.ref,e.event,e.at from pilot_pending_consents c
                join spy_smoke_approval a on a.native=c.native and a.body->>'desk'=c.desk
                join spy_smoke_events e on e.ref=a.ref left join pilot_incident_proofs p
                on (p.ref,p.event)=(e.ref,e.event)
                where c.ref=:ref and c.body->'riskEpochTerms'->>'accounting'='RECONCILED_PAPER_LEDGER'
                and e.body->>'reason'='ConnectTimeout' and e.event like 'INCIDENT:%:occ:%'
                and p.ref is null order by e.at limit 1"""),
                        {"ref": ref},
                    )
                ).one_or_none()
                if (
                    await db.scalar(
                        text(
                            "select body ? 'riskEpochTerms' from pilot_pending_consents where ref=:ref"
                        ),
                        {"ref": ref},
                    )
                )
                else None
            )
            if event is not None:
                from app.services.pilot_incidents import record

                await record(db, args["s"], desk, args["n"], event.ref, event.event, event.at)
        state = await pending.activate(ref)
        if state == "ALREADY_CONSUMED":
            # The ledger heartbeat is deliberately read-only at the broker.
            from app.services.pilot_cost_ledger import heartbeat

            await heartbeat(settings.gate_scope, desk, args["n"])
    except (ValueError, HTTPException, httpx.TransportError, TimeoutError) as exc:
        reason = str(exc)
        if reason == "SPY_TERMINAL_CASH_RECONCILIATION_REQUIRED":
            try:
                async with async_session_factory() as db:
                    w = await retry_witness(db, args, desk)
                    from app.services.auto_ranked_pilot import resolved_alert

                    await resolved_alert(db, (w["ref"], {"native": w["native"]}, w["observation"]))
                if w["observation"]["state"] == "PROTECTED":
                    async with async_session_factory() as db:
                        action = await db.scalar(
                            text("""select a.ref from spy_reprice_consents a
                            where a.recurring=:r and not exists(select from spy_reprice_claims t
                            where t.consent=a.ref) and clock_timestamp() between
                            (a.body->>'validFrom')::timestamptz and (a.body->>'validUntil')::timestamptz"""),
                            {"r": ref},
                        )
                        used = (
                            await db.execute(
                                text("""select r.body from spy_reprice_consents a
                            join spy_reprice_claims t on t.consent=a.ref
                            left join spy_reprice_responses r on r.consent=t.consent
                            where a.recurring=:r"""),
                                {"r": ref},
                            )
                        ).one_or_none()
                    status = "WAITING_FOR_SPY_EXIT"
                    if w["observation"].get("targetReprice"):
                        status = "REPRICED_TARGET_WORKING_STOP_VERIFIED"
                    elif used:
                        status = (
                            "REPRICE_REJECTED_ORIGINAL_PROTECTED"
                            if used.body and used.body.get("httpStatus") in (403, 422)
                            else "REPRICE_OUTCOME_UNCONFIRMED_ORIGINAL_PROTECTED"
                        )
                    return {
                        "state": status,
                        "checkedAt": w["end"],
                        "ref": ref,
                        **({"repriceRef": action} if action else {}),
                    }
            except (ValueError, HTTPException, httpx.TransportError, TimeoutError) as read:
                exc = read
                reason = str(read)
        if unavailable(exc):
            return {"state": "WAITING_FOR_BROKER_VERIFICATION", "ref": ref}
        return {
            "state": "BLOCKED_UNRESOLVED_INCIDENT",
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
            policy = await pending.review(
                db, args.desk, datetime.now(UTC), "infinity", local=True, forward=True, coexist=True
            )
            if getattr(args, "floor", None) is not None:
                from app.services.spy_target_reprice import review

                policy = {
                    "recurring": policy,
                    "exceptionalExit": await review(db, policy, args.floor),
                }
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
    parser.add_argument("--floor")
    print(json.dumps(asyncio.run(main(parser.parse_args()))))
