"""Disabled v2 handoff and GET-only crash recovery for a single successor."""

import asyncio
from datetime import UTC, datetime

from sqlalchemy import text

from app.brokers.alpaca_paper import check_identity
from app.brokers.mechanical_reader import ReceiptReader
from app.config import settings
from app.database import async_session_factory
from app.research.decisions import digest
from app.services import mechanical_receipts as checks
from app.services.mechanical_replay import replay
from app.services.validation_book import account_sample
from app.services.validation_exit_recovery import ref

CONTROL = "alt_paper_control"


async def stage_authority(db, original, expected_ref):
    """Internal, explicit control transaction only. No command exposed on the host."""
    import json

    from app.services import standing_grant

    await standing_grant.require_control_login(db)
    ctx = await checks.context(db, original, "PREFLIGHT")
    await _fence(db, ctx)
    await standing_grant.pinned(db, ctx["scope"], ctx["desk"], ctx["native"], lock=True)
    review = await checks.owner_review(db, original)
    if expected_ref != review["ref"]:
        raise ValueError("SUCCESSOR_REVIEW_DIGEST_REQUIRED")
    await db.execute(
        text("""INSERT INTO mechanical_authority_v2(successor,ref,terms,close_ref)
        VALUES(:s,:r,cast(:t as jsonb),:c)"""),
        dict(
            s=ctx["successor"],
            r=review["ref"],
            t=json.dumps(review["terms"]),
            c=review["terms"]["closeReceipt"],
        ),
    )
    return review["ref"]


async def _fence(db, ctx):
    from app.services.mechanical_fence import fence

    await fence(db, ctx["scope"], ctx["native"], ctx["asset"])


async def authority(db, ctx, close):
    row = (
        (
            await db.execute(
                text("""select * from mechanical_authority_v2
        where successor=:s"""),
                dict(s=ctx["successor"]),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row or row["issuer"] != CONTROL or row["close_ref"] != close:
        raise ValueError("SEPARATE_SUCCESSOR_AUTHORITY_REQUIRED")
    current = await checks.owner_review(db, ctx["original"])
    if current["ref"] != row["ref"] or current["terms"] != row["terms"]:
        raise ValueError("SUCCESSOR_AUTHORITY_CHANGED")
    if await db.scalar(
        text("select 1 from mechanical_revocations_v2 where successor=:s"), dict(s=ctx["successor"])
    ):
        raise ValueError("SUCCESSOR_REVOKED")
    return row["ref"]


async def handoff_check(db, original, ticket, now):
    """Verify the authority chain. Broker book checks still precede the claim."""
    ctx = await checks.context(db, original, "PREFLIGHT")
    if ticket != ctx["successor"]:
        raise ValueError("SUCCESSOR_TICKET_REQUIRED")
    await _fence(db, ctx)
    close, pre = await checks.chain(db, original, now)
    grant = await authority(db, ctx, close)
    return dict(
        ticket=ticket,
        grant=grant,
        preflight=pre,
        authorityVerified=True,
    )


async def recover(original, successor):
    """Only a committed native receipt can resolve a claim. No ACK retries."""
    return await _recover(
        original, successor, async_session_factory, ReceiptReader, lambda: datetime.now(UTC)
    )


async def _recover(original, successor, sessions, reader_factory, clock, *, inspect=None):
    async with sessions.begin() as db:
        ctx = await checks.context(db, original, "PREFLIGHT")
        if successor != ctx["successor"]:
            raise ValueError("SUCCESSOR_TICKET_REQUIRED")
        await _fence(db, ctx)
        native = ctx["native"]
        if native != settings.MOMENTUM_VALIDATION_ACCOUNT_ID:
            raise ValueError("TRIAL_NATIVE_BINDING_CHANGED")
        history = {original: {}, successor: {}}
        for evidence, cmd in await db.execute(
            text("""
            select evidence,body from paper_validation_order_reads where ticket=:i
            and body->>'kind' in ('CANCEL_PAIR','IOC','MARKET','RECOVERY_OCO')"""),
            dict(i=original),
        ):
            kind = cmd["kind"]
            if evidence != ref(original, kind) or kind in history[original]:
                raise ValueError("ORIGINAL_EXIT_INTENT_CONFLICT")
            history[original][kind] = cmd
        rows = (
            (
                await db.execute(
                    text("""
            select c.kind,c.command,c.client,c.preflight,a.issuer,a.terms,a.ref,a.close_ref,
                r.body,r.ref as result_ref,r.original,r.previous,r.writer,r.phase
            from mechanical_claims_v2 c join mechanical_authority_v2 a using(successor)
            join mechanical_check_results r on r.ref=c.preflight
            where c.successor=:s"""),
                    dict(s=successor),
                )
            )
            .mappings()
            .all()
        )
        kinds = {r["kind"] for r in rows}
        valid = True
        for row in rows:
            cmd = row["command"]
            valid &= (
                row["issuer"] == CONTROL
                and digest(row["terms"]) == row["ref"]
                and row["terms"]["successor"] == successor
                and row["terms"]["original"] == original
                and row["terms"].get("originalExitAuthority") == "KEEP_ORIGINAL_EXIT_TERMS"
                and row["close_ref"] == row["previous"] == row["terms"]["closeReceipt"]
                and row["phase"] == "PREFLIGHT"
                and row["original"] == original
                and row["writer"] == checks.WRITER
                and row["body"]["outcome"] == "CONSISTENT"
                and row["body"]["context"]["successor"] == successor
                and digest(row["body"]) == row["preflight"]
                and row["client"] == cmd["client"]
                and cmd["kind"] == row["kind"]
            )
            if row["kind"] == "ENTRY":
                valid &= cmd == dict(
                    kind="ENTRY",
                    client=ctx["successorClient"],
                    ticket=successor,
                    grant=row["ref"],
                    preflight=row["preflight"],
                )
            elif row["kind"] == "CANCEL_PARENT":
                valid &= cmd == dict(
                    kind="CANCEL_PARENT",
                    ticket=successor,
                    parent=cmd.get("parent"),
                    client="vx-" + ref(successor, "CANCEL_PARENT")[:40],
                )
            else:
                history[successor][row["kind"]] = cmd
        valid &= not kinds or "ENTRY" in kinds
        for ticket, claims in history.items():
            valid &= all(cmd["client"] == "vx-" + ref(ticket, k)[:40] for k, cmd in claims.items())
        observed = {}
        exits = {}
        unresolved = {
            (ticket, kind)
            for ticket, claims in history.items()
            for kind in claims
            if kind != "CANCEL_PAIR"
        }
        errors = []
        snap = {}
        try:
            if not valid:
                raise ValueError("COMMITTED_CLAIM_PROVENANCE_CONFLICT")
            reader = reader_factory()
        except Exception as exc:
            return await replay(
                db,
                native,
                {},
                {},
                clock(),
                unknown_claims=unresolved,
                recovery_errors=[type(exc).__name__],
            )
        try:
            async with asyncio.timeout(5):
                check_identity(await reader("/account"), native)
                for ticket, client in (
                    (original, ctx["originalClient"]),
                    (successor, ctx["successorClient"]),
                ):
                    observed[ticket] = await reader.parent(client)
                    claims = history[ticket]
                    found = {}
                    for kind, cmd in claims.items():
                        if kind not in ("CANCEL_PAIR", "IOC", "RECOVERY_OCO"):
                            raise ValueError("EXIT_POLICY_UNSUPPORTED")
                        if kind != "CANCEL_PAIR":
                            row = await reader.parent(cmd["client"])
                            if row is None:
                                errors.append("SELL_LOOKUP_UNRESOLVED")
                            else:
                                unresolved.discard((ticket, kind))
                            found[kind] = row
                    if claims:
                        exits[ticket] = dict(claims=claims, found=found)
                snap = await account_sample(native, read=reader, clock=clock)
        except Exception as exc:
            errors.append(type(exc).__name__)
        finally:
            await reader.close()
        if "ENTRY" not in kinds and observed.get(successor) is not None:
            errors.append("UNCLAIMED_SUCCESSOR_PARENT")
        # A consumed claim with no exact match is lookup-only even on a fresh boot.
        if "ENTRY" in kinds and observed.get(successor) is None:
            errors.append("ENTRY_LOOKUP_UNRESOLVED")
        # An overlapped/missing sell still consumes its full potential share;
        # keep the hold until an authoritative finality policy is qualified.
        result = await replay(
            db,
            native,
            observed,
            snap,
            clock(),
            exits=exits,
            unknown_claims=unresolved,
            recovery_errors=errors,
        )
        if inspect is not None and valid and not errors:
            inspect.update(
                ctx=ctx,
                parents=observed,
                snap=snap,
                history=history,
                rows=rows,
            )
    return result
