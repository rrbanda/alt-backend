"""Read an independently reconciled statement for one exact execution set.

Absent, ambiguous, mutable or misbound evidence never implies zero cost.
The signing key belongs to the statement supplier, not the worker.
"""

import base64
import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import Field

from app.research.decisions import Frozen, digest


class Charge(Frozen):
    postingId: str = Field(min_length=1)
    executionId: str = Field(min_length=1)
    costUsd: Decimal = Field(ge=0, max_digits=24, decimal_places=12)


class Final(Frozen):
    schemaVersion: Literal["PAPER_USD_FINAL_EXECUTION_COSTS_V1"]
    basis: Literal["COMPLETE_ACTUALLY_POSTED_ATTRIBUTED_COSTS"]
    account: str
    scope: str
    desk: str
    position: str
    executions: dict[str, str]
    # Affirmative completeness covers all executions, including those with no fees.
    charges: tuple[Charge, ...]
    totalUsd: Decimal = Field(ge=0, max_digits=24, decimal_places=12)
    statementSha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def lookup(root, key, plan, executions):
    if not root or not key or not executions:
        return None
    ref = digest([plan["scope"], plan["desk"], plan["account"], plan["id"], digest(executions)])
    try:
        with (Path(root) / (ref + ".json")).open("rb") as f:
            raw = f.read(262145)
        if len(raw) > 262144:
            return None
        envelope = json.loads(raw)
        data = base64.b64decode(envelope["body"], validate=True)
        sig = base64.b64decode(envelope["signature"], validate=True)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(sig, data)
        r = Final.model_validate_json(data)
        if (
            (r.scope, r.desk, r.account, r.position)
            != (plan["scope"], plan["desk"], plan["account"], plan["id"])
            or r.executions != executions
            or any(c.executionId not in executions for c in r.charges)
            or len({c.postingId for c in r.charges}) != len(r.charges)
            or sum(c.costUsd for c in r.charges) != r.totalUsd
        ):
            return None
        with (Path(root) / "sources" / r.statementSha256).open("rb") as f:
            blob = f.read(16 * 1024 * 1024 + 1)
        if (
            not blob
            or len(blob) > 16 * 1024 * 1024
            or hashlib.sha256(blob).hexdigest() != r.statementSha256
        ):
            return None
        return hashlib.sha256(data).hexdigest(), r.totalUsd
    except (OSError, KeyError, TypeError, ValueError, InvalidSignature):
        return None
