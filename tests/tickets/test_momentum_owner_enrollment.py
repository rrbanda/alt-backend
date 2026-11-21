from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts.enroll_momentum_owner import verify_packet


def test_offline_proof_cannot_be_rebound_retimed_or_self_trusted():
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    now = datetime.now(UTC)
    ctx = dict(
        owner="test-owner", scope="paper:test", desk="test-desk", native=str(uuid4()), now=now
    )
    terms = dict(
        owner=ctx["owner"],
        scope=ctx["scope"],
        desk=ctx["desk"],
        nativeAccount=ctx["native"],
        mode="PAPER",
        purpose="ALT_MOM_OWNER_KEY_ENROLLMENT_ONLY_V1",
        publicKey=public.hex(),
        keyId=str(uuid4()),
        issuedAt=now.isoformat(),
        expiresAt=(now + timedelta(days=1)).isoformat(),
    )
    packet = dict(terms=terms, signature=key.sign(rfc8785.dumps(terms)).hex())
    fp = sha256(public).hexdigest()
    assert verify_packet(packet, fp, **ctx) == now + timedelta(days=1)
    for changes in (
        dict(owner="other"),
        dict(native=str(uuid4())),
        dict(now=now + timedelta(minutes=15)),
    ):
        with pytest.raises(ValueError):
            verify_packet(packet, fp, **(ctx | changes))
    with pytest.raises(ValueError):
        verify_packet(packet, "untrusted", **ctx)
    with pytest.raises(InvalidSignature):
        verify_packet(packet | {"terms": terms | {"keyId": str(uuid4())}}, fp, **ctx)
