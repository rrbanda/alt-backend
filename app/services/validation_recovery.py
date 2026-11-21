"""Prospective decision for a single freeze epoch. No owner or order authority."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import text

from app.brokers import alpaca_paper as paper
from app.config import settings as s
from app.research.decisions import digest

# Out-of-band independently authenticated reviewer, scoped to installation and account.
# Removing an enrollment invalidates its decision at the next check.
REVIEWERS: dict[tuple[str, str, str], str] = {}


def verify(packet, gate, epoch, scope, desk, native, now):
    b = packet["decision"]
    expected = dict(
        purpose="PROSPECTIVE_PAPER_RECOVERY_V1",
        profile="ALT_MOM_PAPER_VALIDATION_V1",
        historicalCause="UNKNOWN",
        authorizes="OWNER_MAY_REQUEST_ACTIVATION_ONLY",
        gateId=gate.id,
        generation=epoch,
        scope=scope,
        desk=desk,
        native=native,
    )
    actor = b["reviewer"]
    key = REVIEWERS.get((scope, native, actor))
    if (
        not key
        or actor == s.OWNER_SUBJECT
        or gate.gate_status != "FROZEN"
        or any(b.get(k) != v for k, v in expected.items())
        or not b["rationale"].strip()
        or len(bytes.fromhex(b["evidenceSha256"])) != 32
        or str(UUID(b["nonce"])) != b["nonce"]
    ):
        raise ValueError("INDEPENDENT_RECOVERY_REQUIRED")
    issued, end = (paper.stamp(b[k]) for k in ("issuedAt", "expiresAt"))
    if not issued <= now < end <= issued + timedelta(days=1):
        raise ValueError("RECOVERY_DECISION_EXPIRED")
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
        bytes.fromhex(packet["signature"]), rfc8785.dumps(b)
    )
    return digest(b)


async def record(db, packet):
    """Private import only. Validate the native account before recording an immutable decision."""
    import json

    from sqlalchemy import select

    from app.models.account import Account
    from app.models.gate import TradingGate

    paper.configured()
    b = packet["decision"]
    await paper.identity(b["native"])
    gate = await db.scalar(
        select(TradingGate)
        .where(
            TradingGate.environment == s.ENVIRONMENT,
            TradingGate.installation_id == s.INSTALLATION_ID,
        )
        .with_for_update()
    )
    a = await db.get(Account, b["desk"], with_for_update=True)
    if not gate or not a or a.scope != s.gate_scope or a.broker_account_ref != b["native"]:
        raise ValueError("RECOVERY_BINDING_UNKNOWN")
    paper.assert_binding(a)
    epoch = (
        await db.scalar(
            text("select generation from paper_validation_epochs where scope=:s"),
            dict(s=s.gate_scope),
        )
        or 0
    )
    ref = verify(packet, gate, epoch, s.gate_scope, a.id, b["native"], datetime.now(UTC))
    await db.execute(
        text("""insert into paper_validation_recovery_decisions
        (scope,desk,native,generation,packet) values (:s,:d,:n,:e,cast(:p as jsonb))"""),
        dict(s=s.gate_scope, d=a.id, n=b["native"], e=epoch, p=json.dumps(packet)),
    )
    return ref
