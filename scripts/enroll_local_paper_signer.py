"""AR-002: out-of-band operator setup, not an HTTP permission or order approval."""

import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


STORE = """
import asyncio,json,sys
from datetime import UTC,datetime,timedelta
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.ticket import EnrolledSigner
from app.services.audit import append_audit_event
async def main():
    assert settings.gate_scope=='paper:paper-conformance-local' and settings.TRADING_MODE=='PAPER'
    data=json.load(sys.stdin)
    if settings.OWNER_SUBJECT!=data['actor'] or not data['actor']:raise ValueError('Wrong owner')
    async with async_session_factory.begin() as db:
        db.add(EnrolledSigner(key_id=data['id'],actor=settings.OWNER_SUBJECT,scope=settings.gate_scope,
            public_key_hex=data['public'],expires_at=datetime.now(UTC)+timedelta(days=7)))
        await append_audit_event(db,scope=settings.gate_scope,actor=settings.OWNER_SUBJECT,
            event_type='LOCAL_PAPER_SIGNER_ENROLLED',causal_refs=[data['id']])
asyncio.run(main())
"""


def main():
    directory = Path.home() / ".local/share/alpharadar/paper-conformance-desk"
    owner = json.loads((directory / "local-owner.json").read_text())["OWNER_SUBJECT"]
    password = os.environ["PAPER_SIGNER_PASSPHRASE"].encode()
    if len(password) < 12:
        raise SystemExit("Use at least 12 characters.")
    key = Ed25519PrivateKey.generate()
    key_id = str(uuid4())
    path = directory / "owner-signing-key.pem"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
        file.write(
            key.private_bytes(
                ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.BestAvailableEncryption(password)
            )
        )
    data = dict(id=key_id, actor=owner, public=key.public_key().public_bytes_raw().hex())
    proc = subprocess.run(
        ["podman", "exec", "-i", "alpharadar-paper-conformance-api", "python", "-c", STORE],
        input=json.dumps(data),
        text=True,
        capture_output=True,
    )
    if proc.returncode:
        raise SystemExit("Enrollment not confirmed. Retain encrypted key for recovery.")
    (directory / "signer-id.txt").write_text(key_id + "\n")
    print("Owner signing key enrolled for seven days. No ticket signed.")


if __name__ == "__main__":
    main()
