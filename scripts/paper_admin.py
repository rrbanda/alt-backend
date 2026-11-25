"""Private control-container command. No HTTP route, broker write or automatic invocation."""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime

from sqlalchemy import text

from app.auth import User
from app.config import settings
from app.database import async_session_factory
from app.research.decisions import digest
from app.routers.controls import freeze_entries
from app.services import standing_grant as g
from app.services.validation_book import account_sample


async def perform(
    db,
    command,
    desk,
    uid,
    scope=None,
    entry_time="09:45",
    *,
    original=None,
    review_ref=None,
    accept_unknown=False,
    local_review=None,
):
    await g.require_control_login(db)
    user = User(settings.OWNER_SUBJECT, None, settings.gate_scope)
    if command == "stop-paper":
        return await freeze_entries(user, db)
    native = settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    if command in ("enable-auto-paper", "accept-local-review"):
        from pathlib import Path

        from app.services import pilot_pending as pending

        if scope is not None or entry_time != "09:45":
            raise ValueError("FIXED_RANKED_PILOT_REQUIRED")
        if command == "accept-local-review":
            body = local_review
            if isinstance(body, dict) and "exceptionalExit" in body:
                from app.services.spy_target_reprice import accept_pair

                if (
                    body.get("recurring", {}).get("desk") != desk
                    or body["recurring"].get("account") != native
                ):
                    raise ValueError("EXCEPTIONAL_REVIEW_BINDING_CHANGED")
                return await accept_pair(db, body, review_ref, datetime.now(UTC), uid)
            if (
                not isinstance(body, dict)
                or body.get("ownerConsent") != pending.LOCAL
                or digest(body) != review_ref
            ):
                raise ValueError("EXACT_LOCAL_REVIEW_REQUIRED")
        else:
            body = json.loads(Path("/pilot-signed-policy").read_bytes())
            if body.get("ownerConsent") == pending.LOCAL:
                raise ValueError("EXPLICIT_LOCAL_ACTION_REQUIRED")
        if body.get("desk") != desk or body.get("account") != native:
            raise ValueError("SIGNED_POLICY_BINDING_CHANGED")
        ref = await pending.accept(db, body, datetime.now(UTC), host_uid=uid)
        return dict(pendingConsent=ref, state="WAITING_FOR_QUALIFICATION")
    if command == "approve-successor":
        import re

        from app.services import mechanical_gateway as gateway

        if (
            not accept_unknown
            or scope is not None
            or entry_time != "09:45"
            or not all(
                isinstance(k, str) and re.fullmatch("[0-9a-f]{64}", k)
                for k in (original, review_ref)
            )
        ):
            raise ValueError("EXPLICIT_SUCCESSOR_REVIEW_REQUIRED")
        ctx = await gateway.checks.context(db, original, "PREFLIGHT")
        if ctx["desk"] != desk or ctx["native"] != native:
            raise ValueError("SUCCESSOR_OWNER_BINDING_CHANGED")
        grant = await gateway.stage_authority(db, original, review_ref)
        return dict(
            successorGrant=grant,
            accountEnding=native[-4:],
            originalExitAuthority="KEEP_ORIGINAL_EXIT_TERMS",
            session=ctx["nextOpening"],
            acceptedMaximumShares=2,
        )
    if command == "pause-entries":
        epoch = await db.scalar(
            text("select generation from paper_validation_epochs where scope=:s"), {"s": user.scope}
        )
        if type(epoch) is not int:
            raise ValueError("STOP_EPOCH_REQUIRED")
        await g.pinned(db, user.scope, desk, native, lock=True, pilot_epoch=epoch)
        await db.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:k,0))"),
            {"k": "pv-submit:" + user.scope},
        )
        # Older control installations have no successor privileges and cannot
        # issue a successor. Install revocation access together with issuance.
        if await db.scalar(
            text("select has_column_privilege('pilot_pending_revocations','ref','INSERT')")
        ):
            await db.execute(
                text("""insert into pilot_pending_revocations(ref)
                select ref from pilot_pending_consents where native=:n and desk=:d and scope=:s
                on conflict do nothing"""),
                dict(n=native, d=desk, s=user.scope),
            )
        if await db.scalar(
            text("select has_any_column_privilege('mechanical_authority_v2','INSERT')")
        ):
            await db.execute(
                text("""insert into mechanical_revocations_v2(successor)
                select a.successor from mechanical_authority_v2 a join mechanical_pairs_v2 v
                using(successor) where v.native=:n on conflict do nothing"""),
                {"n": native},
            )
        ref = await db.scalar(
            text("""select id from standing_grants where scope=:s and desk=:d and
            native=:n and disabled_at is null and (expires is null or expires>now())
            order by issued desc limit 1"""),
            dict(s=user.scope, d=desk, n=native),
        )
        return dict(
            pausedGrant=await g.disable(db, user, desk, native, ref, datetime.now(UTC))
            if ref
            else None
        )
    dated = command == "approve-nov24-mechanical"
    pilot = command == "enable-auto-paper"
    if pilot:
        if scope is not None or entry_time != "09:45":
            raise ValueError("FIXED_RANKED_PILOT_REQUIRED")
        scope = "swing"
    if dated:
        if scope is not None or entry_time != "09:45":
            raise ValueError("FIXED_DATED_SCOPE")
        scope, entry_time = "mechanical", "09:30"
        if not settings.PAPER_EXECUTOR_IMAGE:
            raise ValueError("DATED_RELEASE_PIN_REQUIRED")
    if command not in (
        "activate-paper",
        "approve-nov24-mechanical",
        "enable-auto-paper",
    ) or scope not in (
        "mechanical",
        "swing",
    ):
        raise ValueError("EXPLICIT_ADMIN_ACTION_REQUIRED")
    epoch = (
        await db.scalar(
            text("select generation from paper_validation_epochs where scope=:s"), {"s": user.scope}
        )
        if pilot
        else None
    )
    if pilot and type(epoch) is not int:
        raise ValueError("PILOT_EPOCH_REQUIRED")
    await g.pinned(db, user.scope, desk, native, pilot_epoch=epoch)
    if entry_time not in ("09:30", "09:45"):
        raise ValueError("INVALID_ENTRY_TIMING")
    snap = await account_sample(native)
    hold = None
    if pilot:
        from app.services import auto_ranked_pilot as ranked_pilot

        hold = await ranked_pilot.original_hold(db, user.scope, desk, native)
        snap = await ranked_pilot.corroborate(
            async_session_factory,
            user.scope,
            desk,
            native,
            snap,
            lambda: datetime.now(UTC),
            hold=hold,
        )
    now = datetime.now(UTC)
    b = g.policy(
        user.scope,
        desk,
        native,
        now,
        swing=scope == "swing",
        market=False,
        admin=True,
        free=scope == "swing",
        at_open=entry_time == "09:30",
        dated_image=settings.PAPER_EXECUTOR_IMAGE if dated else None,
        ranked_pilot=pilot,
        pilot_epoch=epoch,
        historical_reservation=hold,
    )
    ref = await g.enable(db, user, b, digest(b), snap=snap, now=now, admin_uid=uid)
    return dict(
        standingGrant=ref,
        term=g.dated.TERM if dated else g.ADMIN_TERM,
        accountEnding=native[-4:],
        procedureScope=scope,
        entryTimeET=entry_time,
    )


async def main(args):
    async with async_session_factory.begin() as db:
        return await perform(
            db,
            args.command,
            args.desk,
            args.uid,
            args.scope,
            args.entry_time,
            original=args.original,
            review_ref=args.review_ref,
            accept_unknown=args.accept_original_unknown,
            local_review=json.load(sys.stdin) if args.command == "accept-local-review" else None,
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "command",
        choices=(
            "activate-paper",
            "enable-auto-paper",
            "accept-local-review",
            "approve-nov24-mechanical",
            "approve-successor",
            "pause-entries",
            "stop-paper",
        ),
    )
    p.add_argument("--entry-time", choices=("09:30", "09:45"), default="09:45")
    p.add_argument("--scope", choices=("mechanical", "swing"))
    p.add_argument("--desk", required=True)
    p.add_argument("--uid", type=int, required=True)
    p.add_argument("--original")
    p.add_argument("--review-ref")
    p.add_argument("--accept-original-unknown", action="store_true")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    result = asyncio.run(main(args))
    print(json.dumps(result, default=str) if args.json else result)
