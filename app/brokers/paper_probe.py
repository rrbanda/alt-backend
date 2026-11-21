"""AR-002 / BT1: operator-only conformance gateway; never imported by the desk."""

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import httpx
import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, String, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped, mapped_column

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import Base, async_session_factory


class Claim(Base):
    __tablename__ = "paper_probe_claims"
    binding: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_ref: Mapped[str] = mapped_column(String(48), unique=True)
    terms: Mapped[dict] = mapped_column(JSON)
    signature: Mapped[str] = mapped_column(String(128))


class Terms(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    profile: Literal["ALPACA_PAPER_CONFORMANCE_V1"]
    scope: str
    account: str
    asset: str
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")
    clientOrderId: str = Field(pattern=r"^probe-[a-f0-9]{32}$")
    side: Literal["buy"]
    quantity: Literal["1"]
    orderType: Literal["limit"]
    tif: Literal["day"]
    protection: Literal["NONE"]
    limitUsd: str = Field(pattern=r"^(0|[1-9][0-9]{0,3})(\.[0-9]{1,2})?$")
    issuedAt: int
    expiresAt: int

    def canonical(self):
        return rfc8785.dumps(self.model_dump())


def guard():
    paper.configured()
    if (
        not settings.INSTALLATION_ID.startswith("paper-probe-")
        or settings.BOT_MODE != "DISABLED"
        or settings.PAPER_AUTO_APPROVE
        or settings.PAPER_PROBE_MAX_USD <= 0
    ):
        raise ValueError("A dedicated enabled paper-probe installation is required")
    try:
        return Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(settings.PAPER_PROBE_SIGNER_PUBLIC_KEY)
        )
    except ValueError:
        raise ValueError("Configure the enrolled probe signer public key") from None


def validate(terms):
    now = datetime.now(UTC).timestamp()
    if not (
        terms.scope == settings.gate_scope
        and terms.issuedAt <= now < terms.expiresAt
        and 0 < terms.expiresAt - terms.issuedAt <= 120
        and 0 < Decimal(terms.limitUsd) <= settings.PAPER_PROBE_MAX_USD
    ):
        raise ValueError("Terms expired, outside deployment, or above probe cap")


async def preflight(symbol, price, expected=None):
    account = await paper.read("/account")
    native = paper.check_identity(account, expected)
    if (
        account.get("status") != "ACTIVE"
        or account.get("currency") != "USD"
        or account.get("trading_blocked") is not False
        or account.get("account_blocked") is not False
        or Decimal(paper.amount(account.get("cash"))) < price
    ):
        raise ValueError("Active funded USD paper account required")
    if await paper.read("/orders", {"status": "open", "limit": 1}, shape=list) or await paper.read(
        "/positions", shape=list
    ):
        raise ValueError("Use an empty dedicated paper account")
    asset = await paper.read("/assets/" + symbol)
    if (
        asset.get("symbol") != symbol
        or asset.get("class") != "us_equity"
        or asset.get("status") != "active"
        or asset.get("tradable") is not True
    ):
        raise ValueError("Active tradable US equity required")
    market = await paper.read("/clock")
    now = datetime.now(UTC)
    if (
        market.get("is_open") is not True
        or abs((now - paper.stamp(market.get("timestamp"))).total_seconds()) > 10
        or paper.stamp(market.get("next_close")) <= now + timedelta(minutes=3)
    ):
        raise ValueError("Fresh regular session clock required")
    quote = await paper.read(
        f"/stocks/{symbol}/quotes/latest", {"feed": settings.ALPACA_DATA_FEED}, market=True
    )
    q = quote.get("quote") or {}
    bid, ask = Decimal(paper.amount(q.get("bp"))), Decimal(paper.amount(q.get("ap")))
    if (
        quote.get("symbol") != symbol
        or not 0 < bid <= ask
        or not 0 < price <= ask
        or not 0
        <= (now - paper.stamp(q.get("t"))).total_seconds()
        <= settings.DISPLAY_QUOTE_MAX_AGE_SECONDS
    ):
        raise ValueError("Fresh quote and a limit no higher than the observed ask required")
    return native, str(UUID(asset["id"]))


async def prepare(symbol, price):
    guard()
    now = int(datetime.now(UTC).timestamp())
    t = Terms(
        profile="ALPACA_PAPER_CONFORMANCE_V1",
        scope=settings.gate_scope,
        account="",
        asset="",
        symbol=symbol,
        clientOrderId="probe-" + uuid4().hex,
        side="buy",
        quantity="1",
        orderType="limit",
        tif="day",
        protection="NONE",
        limitUsd=price,
        issuedAt=now,
        expiresAt=now + 120,
    )
    validate(t)
    account, asset = await preflight(symbol, Decimal(price))
    return t.model_copy(update={"account": account, "asset": asset})


def binding(account):
    return sha256(("ALPACA_PAPER:" + account).encode()).hexdigest()


async def send_once(t):
    """One HTTP POST, fixed paper host, no redirect, proxy or transport retries."""
    headers = {
        "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
        "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
    }
    body = dict(
        symbol=t.symbol,
        qty=t.quantity,
        side=t.side,
        type=t.orderType,
        time_in_force=t.tif,
        order_class="simple",
        limit_price=t.limitUsd,
        extended_hours=False,
        client_order_id=t.clientOrderId,
    )
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=settings.ALPACA_READ_TIMEOUT_SECONDS
    ) as client:
        r = await client.post(paper.PAPER + "/v2/orders", headers=headers, json=body)
        if r.status_code not in {200, 201}:
            return None
        return r.json()


def observe(t, row):
    if (
        not isinstance(row, dict)
        or row.get("asset_id") != t.asset
        or row.get("symbol") != t.symbol
        or row.get("client_order_id") != t.clientOrderId
        or row.get("side") != t.side
        or row.get("type") != t.orderType
        or row.get("time_in_force") != t.tif
        or row.get("extended_hours") is not False
        or row.get("order_class") not in {"", "simple"}
        or row.get("legs")
        or Decimal(paper.amount(row.get("qty"))) != 1
        or Decimal(paper.amount(row.get("limit_price"))) != Decimal(t.limitUsd)
    ):
        raise ValueError("Broker terms do not match probe")
    filled = paper.amount(row.get("filled_qty"))
    if Decimal(filled) > 1 or not row.get("status"):
        raise ValueError("Invalid broker observation")
    return dict(
        clientOrderId=t.clientOrderId,
        brokerOrderId=str(UUID(row["id"])),
        providerStatus=row["status"],
        reportedFilledUnits=filled,
        protection="NONE",
        evidenceKind="BROKER_PAPER_CONFORMANCE",
    )


async def submit(t, signature, *, sessions=async_session_factory):
    signer = guard()
    validate(t)
    signer.verify(bytes.fromhex(signature), t.canonical())
    account, asset = await preflight(t.symbol, Decimal(t.limitUsd), t.account)
    if account != t.account or asset != t.asset:
        raise ValueError("Binding changed")
    async with sessions.begin() as db:
        claimed = await db.scalar(
            insert(Claim)
            .values(
                binding=binding(account),
                client_ref=t.clientOrderId,
                terms=t.model_dump(),
                signature=signature,
            )
            .on_conflict_do_nothing()
            .returning(Claim.client_ref)
        )
        if not claimed:
            raise ValueError("Probe already claimed: reconcile, do not resubmit")
    try:
        validate(t)
        return observe(t, await send_once(t))
    except (HTTPException, httpx.HTTPError, KeyError, ValueError, TypeError):
        return dict(clientOrderId=t.clientOrderId, state="UNKNOWN", action="RECONCILE")


async def reconcile(*, sessions=async_session_factory):
    # Recovery is read-only and must still work after disabling the write cap.
    account = await paper.identity()
    async with sessions() as db:
        claim = await db.scalar(select(Claim).where(Claim.binding == binding(account)))
        if claim is None or claim.terms["scope"] != settings.gate_scope:
            raise ValueError("No probe in this deployment")
        t = Terms.model_validate(claim.terms)
    try:
        return observe(
            t, await paper.read("/orders:by_client_order_id", {"client_order_id": t.clientOrderId})
        )
    except (HTTPException, ValueError, KeyError, TypeError):
        return dict(clientOrderId=t.clientOrderId, state="UNKNOWN", action="RECONCILE")


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("prepare")
    preview.add_argument("symbol")
    preview.add_argument("limit_usd")
    approved = commands.add_parser("submit")
    approved.add_argument("manifest", type=Path)
    approved.add_argument("signature_file", type=Path)
    commands.add_parser("reconcile")
    args = parser.parse_args()
    if args.command == "prepare":
        print((await prepare(args.symbol, args.limit_usd)).canonical().decode(), end="")
    elif args.command == "submit":
        t = Terms.model_validate_json(args.manifest.read_bytes())
        print(json.dumps(await submit(t, args.signature_file.read_bytes().hex())))
    else:
        print(json.dumps(await reconcile()))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except InvalidSignature:
        raise SystemExit("Signature did not verify")
