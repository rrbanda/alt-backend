"""AR-002/004: local Paper-only credential verification; no default credential."""

import hashlib
import hmac
import json
import os
import re
import stat
from datetime import datetime
from pathlib import Path

from app.config import settings as s

READS = frozenset({"status", "positions", "orders", "fills", "performance", "reconciliation"})


def private_record(path):
    if not path:
        raise ValueError("CREDENTIAL_NOT_CONFIGURED")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > 8192
        ):
            raise ValueError("UNTRUSTED_CREDENTIAL_RECORD")
        return json.load(f)


def bound(native):
    return (
        s.TRADING_MODE == "PAPER"
        and s.ENVIRONMENT == "paper"
        and s.INSTALLATION_ID == "local-strategy-shadow"
        and native
        and native == s.MOMENTUM_VALIDATION_ACCOUNT_ID
        and s.ALPACA_BASE_URL.rstrip("/") == "https://paper-api.alpaca.markets"
    )


def service(token, permission, now):
    if not token or permission not in READS:
        raise ValueError("READ_KEY_REQUIRED")
    m = re.fullmatch(r"arread_([0-9a-f]{32})\.([0-9a-f]{64})", token)
    if not m or not s.PAPER_SERVICE_KEY_DIR:
        raise ValueError("INVALID_READ_KEY")
    r = private_record(Path(s.PAPER_SERVICE_KEY_DIR) / (m[1] + ".json"))
    if (
        not bound(r["native"])
        or r["scope"] != s.gate_scope
        or r["type"] != "SERVICE_READ_V1"
        or r["id"] != m[1]
        or not set(r["permissions"]) <= READS
        or permission not in r["permissions"]
        or not datetime.fromisoformat(r["issued"]) <= now < datetime.fromisoformat(r["expires"])
        or not hmac.compare_digest(r["hash"], hashlib.sha256(token.encode()).hexdigest())
    ):
        raise ValueError("SERVICE_SCOPE_DENIED")
    return r


def local_owner(passphrase, native):
    """Call only in the dedicated privileged CLI, with its separately provisioned verifier."""
    from app.auth import User

    if (
        s.BOT_MODE != "DISABLED"
        or s.MOMENTUM_VALIDATION_WORKER
        or s.POSTFILL_PAPER_ENABLED
        or not bound(native)
        or not s.OWNER_SUBJECT
        or not s.PAPER_CLI_OWNER_VERIFIER
    ):
        raise ValueError("PAPER_OWNER_CONTROL_REQUIRED")
    r = private_record(s.PAPER_CLI_OWNER_VERIFIER)
    if (
        r.get("type") != "PAPER_CLI_OWNER_V1"
        or r["owner"] != s.OWNER_SUBJECT
        or r["native"] != native
        or r["scope"] != s.gate_scope
        or len(passphrase.encode()) > 256
        or len(passphrase) < 16
    ):
        raise ValueError("OWNER_AUTHENTICATION_FAILED")
    derived = hashlib.scrypt(
        passphrase.encode(),
        salt=bytes.fromhex(r["salt"]),
        n=2**17,
        r=8,
        p=1,
        maxmem=256 * 2**20,
        dklen=32,
    )
    if not hmac.compare_digest(derived.hex(), r["verifier"]):
        raise ValueError("OWNER_AUTHENTICATION_FAILED")
    return User(s.OWNER_SUBJECT, None, s.gate_scope)
