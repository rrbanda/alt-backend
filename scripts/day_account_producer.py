"""Independent accounting-side signer. Serve only on a private Unix socket."""

import argparse
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import stat
from uuid import UUID

import rfc8785
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class Challenge(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scope: str = Field(max_length=256)
    deskAccount: str = Field(max_length=128)
    nativeAccount: str = Field(max_length=128)
    assetId: str = Field(max_length=36)
    runId: str = Field(pattern="^[0-9a-f]{64}$")
    signalId: str = Field(pattern="^[0-9a-f]{64}$")
    termsDigest: str = Field(pattern="^[0-9a-f]{64}$")
    entryExpiresAt: str = Field(max_length=40)


def private_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("Private accounting file required")
        raw = f.read(1048577)
    if len(raw) > 1048576:
        raise ValueError("Oversized accounting file")
    return raw


def app_for(directory, key, scope, desk, native):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/funding")
    def funding(c: Challenge):
        try:
            if (c.scope, c.deskAccount, c.nativeAccount) != (scope, desk, native) or str(
                UUID(c.assetId)
            ) != c.assetId:
                raise ValueError()
            # The financial fields come exclusively from the accounting process's
            # private snapshot. Never refresh its clocks when binding a signal.
            b = json.loads(private_read(directory / (c.assetId + ".json")))
            if any(
                b[k] != v
                for k, v in dict(
                    profile="DAY_ACCOUNT_LEDGER_V1",
                    scope=scope,
                    deskAccount=desk,
                    nativeAccount=native,
                    assetId=c.assetId,
                    currency="USD",
                ).items()
            ) or any(k in b for k in ("runId", "signalId", "termsDigest")):
                raise ValueError()
            now = datetime.now(UTC)
            at = datetime.fromisoformat(b["asOf"])
            end = min(
                datetime.fromisoformat(c.entryExpiresAt),
                datetime.fromisoformat(b["expiresAt"]),
                at + timedelta(seconds=60),
            )
            if not at <= now < end:
                raise ValueError()
            body = b | dict(
                runId=c.runId,
                signalId=c.signalId,
                termsDigest=c.termsDigest,
                expiresAt=end.isoformat(),
            )
            return dict(body=body, signature=key.sign(rfc8785.dumps(body)).hex())
        except (ValueError, KeyError, TypeError, OSError, OverflowError):
            raise HTTPException(409, "No current accounting evidence") from None

    return app


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("socket", "snapshots", "key"):
        p.add_argument(name, type=Path)
    for name in ("scope", "desk", "native"):
        p.add_argument(name)
    a = p.parse_args()
    if a.socket.exists() or not a.socket.is_absolute():
        p.error("Use an unused absolute socket path")
    for d in (a.socket.parent, a.snapshots):
        info = d.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            p.error("Private directories required")
    key = serialization.load_pem_private_key(private_read(a.key), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        p.error("Independent Ed25519 accounting key required")
    os.umask(0o077)
    uvicorn.run(
        app_for(a.snapshots, key, a.scope, a.desk, a.native), uds=str(a.socket), access_log=False
    )
