"""Operator-only Paper key enrollment. Accepts a public key and offline signature."""

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import select

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.gate import TradingGate
from app.models.ticket import EnrolledSigner
from app.services.audit import append_audit_event


def verify_packet(packet, fingerprint, *, owner, scope, desk, native, now):
    b = packet["terms"]
    expected = dict(
        purpose="ALT_MOM_OWNER_KEY_ENROLLMENT_ONLY_V1",
        mode="PAPER",
        owner=owner,
        scope=scope,
        desk=desk,
        nativeAccount=native,
    )
    if (
        not owner
        or any(b.get(k) != v for k, v in expected.items())
        or set(b) != set(expected) | {"publicKey", "keyId", "issuedAt", "expiresAt"}
        or str(UUID(b["keyId"])) != b["keyId"]
    ):
        raise ValueError("ENROLLMENT_BINDING_MISMATCH")
    key = bytes.fromhex(b["publicKey"])
    issued, expires = (paper.stamp(b[k]) for k in ("issuedAt", "expiresAt"))
    if (
        sha256(key).hexdigest() != fingerprint
        or not issued <= now < issued + timedelta(minutes=15)
        or not now < expires <= issued + timedelta(days=7)
    ):
        raise ValueError("KEY_OR_VALIDITY_MISMATCH")
    Ed25519PublicKey.from_public_bytes(key).verify(
        bytes.fromhex(packet["signature"]), rfc8785.dumps(b)
    )
    return expires


async def run(args):
    s = settings
    paper.configured()
    if (
        s.gate_scope != "paper:local-strategy-shadow"
        or not s.OWNER_SUBJECT
        or s.BOT_MODE != "DISABLED"
        or s.POSTFILL_PAPER_ENABLED
    ):
        raise ValueError("EXISTING_READ_ONLY_PAPER_INSTALLATION_REQUIRED")
    await paper.identity(args.native)
    async with async_session_factory.begin() as db:
        gate = await db.scalar(
            select(TradingGate)
            .where(
                TradingGate.environment == s.ENVIRONMENT,
                TradingGate.installation_id == s.INSTALLATION_ID,
            )
            .with_for_update()
        )
        a = await db.get(Account, args.desk, with_for_update=True)
        if (
            not a
            or a.scope != s.gate_scope
            or a.broker_account_ref != args.native
            or not gate
            or gate.gate_status != "FROZEN"
        ):
            raise ValueError("FROZEN_DESK_BINDING_REQUIRED")
        paper.assert_binding(a)
        if args.command == "enroll":
            packet = json.loads(args.packet.read_bytes())
            expires = verify_packet(
                packet,
                args.trusted_fingerprint,
                owner=s.OWNER_SUBJECT,
                scope=a.scope,
                desk=a.id,
                native=args.native,
                now=datetime.now(UTC),
            )
            b = packet["terms"]
            kid = b["keyId"]
            if await db.get(EnrolledSigner, kid):
                raise ValueError("KEY_ID_ALREADY_USED")
            db.add(
                EnrolledSigner(
                    key_id=kid,
                    actor=s.OWNER_SUBJECT,
                    scope=a.scope,
                    public_key_hex=b["publicKey"],
                    expires_at=expires,
                )
            )
            action = "ENROLLED"
        else:
            kid = args.key_id
            en = await db.get(EnrolledSigner, kid, with_for_update=True)
            if not en or en.scope != a.scope or en.actor != s.OWNER_SUBJECT:
                raise ValueError("SCOPED_KEY_NOT_FOUND")
            en.revoked = True
            action = "REVOKED"
        await append_audit_event(
            db,
            scope=a.scope,
            actor=s.OWNER_SUBJECT,
            event_type="MOM_OWNER_KEY_" + action,
            causal_refs=[a.id, kid],
            payload_redacted={"mode": "PAPER"},
        )
    print(action, "(key only; no mandate or order authorized)")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--desk", required=True)
    cli.add_argument("--native", required=True)
    sub = cli.add_subparsers(dest="command", required=True)
    en = sub.add_parser("enroll")
    en.add_argument("--packet", required=True, type=Path)
    en.add_argument(
        "--trusted-fingerprint", required=True, help="Independently authenticated owner key SHA-256"
    )
    sub.add_parser("revoke").add_argument("--key-id", required=True)
    asyncio.run(run(cli.parse_args()))
