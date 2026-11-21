"""Private operator commands: prepare a non-authorizing draft or import a signed recovery."""

import argparse
import asyncio
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select, text

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.gate import TradingGate
from app.services.validation_gate import ACK, LIMITS, PROFILE
from app.services.validation_recovery import record


async def run(args):
    local = args.command.startswith("owner-")
    if local or args.command.startswith("standing-"):
        from fastapi.security import HTTPAuthorizationCredentials

        from app.auth import require_auth
        from app.research.decisions import digest
        from app.services import standing_grant as g
        from app.services.validation_book import account_sample

        native = settings.MOMENTUM_VALIDATION_ACCOUNT_ID
        if local:
            import getpass

            from app.services.paper_credentials import local_owner

            if not sys.stdin.isatty():
                raise ValueError("INTERACTIVE_OWNER_TERMINAL_REQUIRED")
            user = local_owner(getpass.getpass("Paper owner passphrase: "), native)
        else:
            user = require_auth(
                HTTPAuthorizationCredentials(
                    scheme="Bearer", credentials=sys.stdin.readline().strip()
                )
            )
        action = args.command.split("-", 1)[1]
        async with async_session_factory.begin() as db:
            if action == "freeze":
                from app.routers.controls import freeze_entries

                return await freeze_entries(user, db)
            if action == "disable":
                return dict(
                    disabled=await g.disable(
                        db, user, args.desk, native, args.grant, datetime.now(UTC)
                    )
                )
            if action == "preview":
                if local and args.until_disabled and not settings.PAPER_CLI_UNTIL_DISABLED:
                    raise ValueError("BACKEND_OWNER_PROFILE_DISABLED")
                await g.pinned(db, user.scope, args.desk, native)
                await paper.identity(native)
                b = g.policy(
                    user.scope,
                    args.desk,
                    native,
                    datetime.now(UTC),
                    args.swing,
                    args.market_fallback,
                    until_disabled=local and args.until_disabled,
                )
                return dict(
                    label="Enable automatic Alpaca Paper trading",
                    policy=b,
                    digest=digest(b),
                    status="PREVIEW_ONLY",
                )
            packet = json.loads(args.packet.read_bytes())
            if local:
                if (
                    not isinstance(packet.get("digest"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", packet["digest"])
                    or digest(packet["policy"]) != packet["digest"]
                ):
                    raise ValueError("CHANGED_REVIEW_PACKET")
                print(json.dumps(packet["policy"], indent=2), file=sys.stderr)
                if (
                    input(
                        "Type ENABLE PAPER followed by a space and this digest: "
                        + packet["digest"]
                        + "\n"
                    )
                    != "ENABLE PAPER " + packet["digest"]
                ):
                    raise ValueError("EXPLICIT_PAPER_CONSENT_REQUIRED")
            snap = await account_sample(native)
            ref = await g.enable(
                db,
                user,
                packet["policy"],
                packet["digest"],
                snap=snap,
                now=datetime.now(UTC),
                owner_cli=local,
            )
            return dict(standingGrant=ref)
    if args.command in {"auto-once-draft", "auto-once-enable"}:
        from fastapi.security import HTTPAuthorizationCredentials

        from app.auth import require_auth
        from app.research.decisions import digest
        from app.services.paper_auto import configured, enable, policy

        native = settings.MOMENTUM_VALIDATION_ACCOUNT_ID
        configured(native)
        user = require_auth(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=sys.stdin.readline().strip())
        )
        async with async_session_factory.begin() as db:
            if args.command == "auto-once-enable":
                i = await enable(db, user, args.desk, native, args.digest)
                return dict(once=True, intent=i)
            from app.services.paper_auto import pinned

            await pinned(db, args.desk, native, lock=False)
            await paper.identity(native)
            a = await paper.read("/assets/AAPL")
            b = policy(args.desk, native, a["id"])
            return dict(status="DRAFT_ONLY", policy=b, digest=digest(b))
    if args.command == "import-recovery":
        async with async_session_factory.begin() as db:
            return dict(decision=await record(db, json.loads(args.packet.read_bytes())))
    if args.command in {"activate", "approve-ticket"}:
        from fastapi.security import HTTPAuthorizationCredentials

        from app.auth import require_auth
        from app.services.validation_book import account_sample, no_competing_reservations
        from app.services.validation_gate import activate, approve_ticket

        # Supplied by authenticated desk integration, never from a chat message.
        user = require_auth(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=sys.stdin.readline().strip())
        )
        packet = json.loads(args.packet.read_bytes())
        desk, native = packet["desk"], packet["account"]
        expires = paper.stamp(packet["expires"])
        async with async_session_factory.begin() as db:
            if args.command == "activate":
                obs = await account_sample(native)
                await no_competing_reservations(db, desk, native)
                await activate(
                    db,
                    user,
                    desk,
                    native,
                    expires,
                    packet["approvedDigest"],
                    obs,
                    datetime.now(UTC),
                )
            else:
                await approve_ticket(
                    db,
                    user,
                    desk,
                    native,
                    packet["order"],
                    packet["approvedDigest"],
                    expires,
                    datetime.now(UTC),
                )
        return dict(receipt=packet["approvedDigest"], command=args.command)
    async with async_session_factory() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        s = settings
        a = (
            await db.scalars(
                select(Account).where(
                    Account.scope == s.gate_scope,
                    Account.disconnected_at.is_(None),
                    Account.broker_account_ref.is_not(None),
                )
            )
        ).one()
        paper.assert_binding(a)
        await paper.identity(a.broker_account_ref)
        gate = (
            await db.scalars(
                select(TradingGate).where(
                    TradingGate.environment == s.ENVIRONMENT,
                    TradingGate.installation_id == s.INSTALLATION_ID,
                )
            )
        ).one()
        if gate.gate_status != "FROZEN":
            raise ValueError("FROZEN_GATE_REQUIRED")
        epoch = (
            await db.scalar(
                text("select generation from paper_validation_epochs where scope=:s"),
                dict(s=s.gate_scope),
            )
            or 0
        )
        now = datetime.now(UTC)
        return dict(
            status="DRAFT_ONLY",
            profile=PROFILE,
            mode="PAPER",
            strategy="ALT-MOM-01.1.0.0",
            scope=a.scope,
            desk=a.id,
            account=a.broker_account_ref,
            limits=LIMITS,
            exception=ACK,
            issuedAt=now.isoformat(),
            expires=(now + timedelta(minutes=15)).isoformat(),
            gateId=gate.id,
            generation=epoch,
            historicalCause="UNKNOWN",
            authenticatedApproval=None,
            orderAuthority=False,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("draft")
    sub.add_parser("owner-freeze")
    pv = sub.add_parser("owner-preview")
    pv.add_argument("--desk", required=True)
    pv.add_argument("--until-disabled", action="store_true")
    pv.add_argument("--swing", action="store_true")
    pv.add_argument("--market-fallback", action="store_true")
    sub.add_parser("owner-enable").add_argument("packet", type=Path)
    ds = sub.add_parser("owner-disable")
    ds.add_argument("--desk", required=True)
    ds.add_argument("--grant", required=True)
    sp = sub.add_parser("standing-preview")
    sp.add_argument("--desk", required=True)
    sp.add_argument("--swing", action="store_true")
    sp.add_argument("--market-fallback", action="store_true")
    sub.add_parser("standing-enable").add_argument("packet", type=Path)
    sd = sub.add_parser("standing-disable")
    sd.add_argument("--desk", required=True)
    sd.add_argument("--grant", required=True)
    sub.add_parser("auto-once-draft").add_argument("--desk", required=True)
    ap = sub.add_parser("auto-once-enable")
    ap.add_argument("--desk", required=True)
    ap.add_argument("--digest", required=True)
    sub.add_parser("import-recovery").add_argument("packet", type=Path)
    for cmd in ("activate", "approve-ticket"):
        sub.add_parser(cmd).add_argument("packet", type=Path)
    print(json.dumps(asyncio.run(run(parser.parse_args())), sort_keys=True))
