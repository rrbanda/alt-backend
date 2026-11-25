"""Stage owner-signed pilot consent now; consume the same bytes only on qualification."""

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.auth import User
from app.brokers.alpaca_paper import stamp
from app.config import settings
from app.database import async_session_factory
from app.research.decisions import digest
from app.services import auto_ranked_pilot as pilot
from app.services import standing_grant as grant
from app.services.validation_book import account_sample

LOCAL = "MAC_OWNER_AUTO_PAPER_V1"


async def review(db, desk, issued, activate_before, *, local=False, forward=False, coexist=False):
    await grant.require_control_login(db)
    scope, native = settings.gate_scope, settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    epoch = await db.scalar(
        text("select generation from paper_validation_epochs where scope=:s"), dict(s=scope)
    )
    if type(epoch) is not int:
        raise ValueError("PILOT_EPOCH_REQUIRED")
    await grant.pinned(db, scope, desk, native, pilot_epoch=epoch)
    hold = await pilot.original_hold(db, scope, desk, native)
    from app.services import protected_commissioning as legacy

    return grant.policy(
        scope,
        desk,
        native,
        issued,
        swing=True,
        admin=True,
        free=True,
        ranked_pilot=True,
        pilot_epoch=epoch,
        historical_reservation=hold,
        activation_window=(activate_before, settings.PAPER_EXECUTOR_IMAGE),
        local_pilot=local,
        forward_risk=forward,
        legacy_commissioning=await legacy.contract(db, scope, desk, native) if coexist else None,
    )


async def fence(db, scope):
    await db.execute(
        text("select pg_advisory_xact_lock(hashtextextended('pv-submit:'||:s,0))"), {"s": scope}
    )


async def accept(db, body, now, *, host_uid):
    """Caller commits this receipt alone. No broker or worker action."""
    await grant.require_control_login(db)
    if type(host_uid) is not int or host_uid < 0:
        raise ValueError("AUTHENTICATED_CONTROL_REQUIRED")
    await fence(db, settings.gate_scope)
    issued = stamp(body["issued"])
    local = body.get("ownerConsent") == LOCAL
    if (body if local else grant.unsigned(body)) != await review(
        db,
        body["desk"],
        issued,
        body["activateBefore"],
        local=local,
        forward="riskEpochTerms" in body,
        coexist="legacyCommissioning" in body,
    ):
        raise ValueError("PENDING_POLICY_CHANGED")
    if (
        not issued <= now < issued + timedelta(minutes=5)
        or not local
        and now >= stamp(body["activateBefore"])
    ):
        raise ValueError("STALE_OWNER_REVIEW")
    if not local:
        await grant.signed_pilot(db, body)
    ref = digest(body)
    if local:
        # Only an explicit, fresh local acceptance may retire an unconsumed
        # local receipt for a prior release. Never edit or reuse that receipt.
        await db.execute(
            text("""insert into pilot_pending_revocations(ref)
            select c.ref from pilot_pending_consents c where c.native=:n and c.scope=:s
            and c.desk=:d and c.body->>'ownerConsent'=:local
            and c.body->>'releaseImage'<>:image
            and not exists(select 1 from standing_grants g where g.id=c.ref)
            on conflict do nothing"""),
            dict(
                n=body["account"],
                s=body["scope"],
                d=body["desk"],
                local=LOCAL,
                image=body["releaseImage"],
            ),
        )
    if await db.scalar(
        text("""select exists(select 1 from pilot_pending_consents c
       join paper_validation_epochs e on e.scope=c.scope and e.generation=c.generation
       where native=:n and ref<>:r
       and (body->>'activateBefore')::timestamptz>clock_timestamp() and not exists(
       select 1 from pilot_pending_revocations v where v.ref=c.ref))"""),
        dict(n=body["account"], r=ref),
    ):
        raise ValueError("OTHER_PENDING_AUTHORIZATION")
    await db.execute(
        text("""insert into pilot_pending_consents(ref,scope,desk,native,generation,body,host_uid)
        values(:r,:s,:d,:n,:g,cast(:b as jsonb),:uid) on conflict(ref) do nothing"""),
        dict(
            r=ref,
            s=body["scope"],
            d=body["desk"],
            n=body["account"],
            g=body["generation"],
            b=json.dumps(body),
            uid=host_uid,
        ),
    )
    await require_pending(db, body, ref, now)
    return ref


async def require_pending(db, b, ref, now):
    if (
        digest(b) != ref
        or b["releaseImage"] != settings.PAPER_EXECUTOR_IMAGE
        or not stamp(b["issued"]) <= now
        or (b.get("ownerConsent") != LOCAL and now >= stamp(b["activateBefore"]))
        or not await db.scalar(
            text("""select exists(select 1 from pilot_pending_consents c where c.ref=:r
        and c.body=cast(:b as jsonb) and c.issuer='alt_paper_control'
        and c.accepted<=clock_timestamp()
        and clock_timestamp()<(c.body->>'activateBefore')::timestamptz and not exists(
        select 1 from pilot_pending_revocations v where v.ref=c.ref))"""),
            dict(r=ref, b=json.dumps(b)),
        )
    ):
        raise ValueError("PENDING_CONSENT_NOT_CURRENT")


async def require_local(db, b):
    if (
        "ownerSignature" in b
        or b.get("activateBefore") != "infinity"
        or b.get("validity") != "UNTIL_PAUSED_OR_STOPPED"
        or b.get("ownerConsent") != LOCAL
        or b.get("pilotPolicy") != pilot.POLICY
        or b.get("account") != settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    ):
        raise ValueError("LOCAL_PILOT_POLICY_REQUIRED")
    await require_pending(db, b, digest(b), datetime.now(UTC))


async def activate(ref, *, sessions=async_session_factory, clock=lambda: datetime.now(UTC)):
    async with sessions() as db:
        await grant.require_control_login(db)
        pending = (
            await db.execute(
                text("select body,host_uid from pilot_pending_consents where ref=:r"), dict(r=ref)
            )
        ).one_or_none()
        if not pending:
            raise ValueError("PENDING_CONSENT_REQUIRED")
        b, uid = pending
        # The grant commit can outlive the supervisor process that made it.
        # Observing it on restart does not require a second clean (flat) book.
        # A disabled grant may still own exits; it cannot authorize entry.
        existing = (
            await db.execute(
                text("select policy,disabled_at from standing_grants where id=:r"), {"r": ref}
            )
        ).one_or_none()
        if existing:
            if (
                existing.policy != b
                or digest(b) != ref
                or b.get("releaseImage") != settings.PAPER_EXECUTOR_IMAGE
            ):
                raise ValueError("CONSUMED_POLICY_CHANGED")
            if existing.disabled_at is not None:
                return "PAUSED"
            await grant.active(db, b["scope"], b["desk"], b["account"], clock(), grant_id=ref)
            return "ALREADY_CONSUMED"
        await require_pending(db, b, ref, clock())
        await grant.verify_pilot_owner(db, b)
        await grant.pinned(db, b["scope"], b["desk"], b["account"], pilot_epoch=b["generation"])
        if "riskEpochTerms" in b and "legacyCommissioning" not in b:
            latest = await pilot.terminal_row(db, b["scope"], b["desk"], b["account"])
            if latest[-1].get("state") == "FLAT" and latest[-1].get("cashTied") is not True:
                from app.services.pilot_risk_epoch import tie_posted_spy_cost

                await tie_posted_spy_cost(db, b, ref, await account_sample(b["account"]))
                await db.commit()
        if "legacyCommissioning" not in b:
            await pilot.terminal(db, b["scope"], b["desk"], b["account"])
    # Broker GETs only until qualified. Revalidate after the independent reads.
    snap = await pilot.corroborate(
        sessions,
        b["scope"],
        b["desk"],
        b["account"],
        await account_sample(b["account"]),
        clock,
        hold=b["historicalReservation"],
        legacy=b.get("legacyCommissioning"),
    )
    async with sessions.begin() as db:
        await grant.pinned(
            db, b["scope"], b["desk"], b["account"], lock=True, pilot_epoch=b["generation"]
        )
        await fence(db, b["scope"])
        await require_pending(db, b, ref, clock())
        if await db.scalar(text("select 1 from standing_grants where id=:r"), dict(r=ref)):
            return "ALREADY_CONSUMED"
        if "riskEpochTerms" in b:
            from app.services.pilot_risk_epoch import establish

            await establish(db, b, ref, snap, clock())
        await grant.enable(
            db,
            User(settings.OWNER_SUBJECT, None, settings.gate_scope),
            b,
            ref,
            snap=snap,
            now=clock(),
            admin_uid=uid,
        )
    return "ACTIVATED"
