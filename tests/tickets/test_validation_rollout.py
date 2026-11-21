from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import rfc8785
from alembic import command
from alembic.config import Config
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import text

from app.services import validation_recovery as recovery


async def test_roundtrip_preserves_unknown_preexisting_freeze(engine):
    def change(cx, revision):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        (command.downgrade if revision == "0042" else command.upgrade)(cfg, revision)

    async with engine.begin() as cx:
        await cx.run_sync(change, "0042")
        await cx.execute(
            text("""insert into trading_gates(environment,installation_id,gate_status,updated_by)
            values('test','historical','FROZEN','prior-operator')""")
        )
        query = text(
            "select row_to_json(t)::text from trading_gates t where installation_id='historical'"
        )
        before = await cx.scalar(query)
        for revision in ("0043", "0042", "0043"):
            await cx.run_sync(change, revision)
            assert await cx.scalar(query) == before
        assert await cx.scalar(text("select count(*) from paper_validation_gates")) == 0


def test_recovery_signature_cannot_change_history_or_epoch(monkeypatch):
    now = datetime.now(UTC)
    k = Ed25519PrivateKey.generate()
    gate = SimpleNamespace(id=1, gate_status="FROZEN")
    monkeypatch.setitem(
        recovery.REVIEWERS,
        ("scope", "native", "independent"),
        k.public_key().public_bytes_raw().hex(),
    )
    b = dict(
        purpose="PROSPECTIVE_PAPER_RECOVERY_V1",
        profile="ALT_MOM_PAPER_VALIDATION_V1",
        historicalCause="UNKNOWN",
        authorizes="OWNER_MAY_REQUEST_ACTIVATION_ONLY",
        gateId=1,
        generation=0,
        scope="scope",
        desk="desk",
        native="native",
        reviewer="independent",
        rationale="fixture",
        nonce=str(uuid4()),
        evidenceSha256="a" * 64,
        issuedAt=now.isoformat(),
        expiresAt=(now + timedelta(hours=1)).isoformat(),
    )
    packet = dict(decision=b, signature=k.sign(rfc8785.dumps(b)).hex())
    args = (gate, 0, "scope", "desk", "native", now)
    assert recovery.verify(packet, *args)
    with pytest.raises(ValueError):
        recovery.verify(packet, gate, 1, *args[2:])
    with pytest.raises(InvalidSignature):
        recovery.verify(packet | {"decision": b | {"rationale": "modified"}}, *args)
