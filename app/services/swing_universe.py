"""Verify an independently supplied, complete T-close common-share master.

Read-only input to capture. No signing operation, grant or broker transport.
The pinned supplier must be qualified for completeness and symbol/UUID mapping.
"""

import hashlib
from datetime import date
from pathlib import Path
from typing import Literal
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AwareDatetime, Field

from app.research.alt_mom import ET
from app.research.decisions import Frozen


class Listing(Frozen):
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")
    asset: UUID | None
    # Null asset means supplier affirmatively established no broker listing.
    firstTradingSession: date


class Master(Frozen):
    schemaVersion: Literal["US_LISTED_COMMON_ALPACA_PAPER_CLOSE_V1"]
    session: date
    asOf: AwareDatetime
    coverage: Literal["ALL_US_LISTED_COMMON_INCLUDING_UNTRADEABLE"]
    sourceSha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    listings: tuple[Listing, ...] = Field(min_length=1)


def load(root, public_key, session, close, now):
    base = Path(root) / session.isoformat()
    with base.with_suffix(".json").open("rb") as f:
        raw = f.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("MASTER_TOO_LARGE")
    sig = base.with_suffix(".sig").read_bytes()
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(sig, raw)
    master = Master.model_validate_json(raw)
    if (
        master.session != session
        or master.asOf.astimezone(ET).date() != session
        or not close <= master.asOf <= now
        or any(r.firstTradingSession > session for r in master.listings)
    ):
        raise ValueError("MASTER_VINTAGE_MISMATCH")
    with (Path(root) / "sources" / master.sourceSha256).open("rb") as f:
        blob = f.read(64 * 1024 * 1024 + 1)
    if (
        not blob
        or len(blob) > 64 * 1024 * 1024
        or hashlib.sha256(blob).hexdigest() != master.sourceSha256
    ):
        raise ValueError("MASTER_SOURCE_MISMATCH")
    return master, raw, sig


def reconcile(master, assets, warmup):
    by_symbol = {}
    ids = set()
    for a in assets:
        if a["symbol"] in by_symbol or a["id"] in ids:
            raise ValueError("AMBIGUOUS_NATIVE_DIRECTORY")
        by_symbol[a["symbol"]] = a
        ids.add(a["id"])
    selected = {}
    exclusions = {}
    seen = set()
    mapped = set()
    for r in master.listings:
        if r.symbol in seen or r.asset is not None and r.asset in mapped:
            raise ValueError("AMBIGUOUS_SECURITY_MASTER")
        seen.add(r.symbol)
        a = by_symbol.get(r.symbol)
        if r.asset is None:
            if a or r.symbol in selected:
                raise ValueError("MASTER_BROKER_CONFLICT")
            exclusions[r.symbol] = "NO_BROKER_LISTING"
            continue
        mapped.add(r.asset)
        if not a or a["id"] != str(r.asset):
            raise ValueError("MASTER_BROKER_CONFLICT")
        if a["class"] != "us_equity" or a["status"] != "active" or a["tradable"] is not True:
            exclusions[r.symbol] = "BROKER_INELIGIBLE"
        elif r.firstTradingSession > warmup:
            exclusions[r.symbol] = "LISTED_AFTER_REQUIRED_WARMUP"
        else:
            selected[r.symbol] = a["id"]
    return selected, exclusions
