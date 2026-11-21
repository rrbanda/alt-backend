"""AR-002/004: attest the unrelated long inventory of a one-use shared paper ticket."""

import json
from decimal import Decimal as D
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select

from app.models.holding import Holding


def inventory_digest(lines, target):
    positions = {}
    for asset, qty in lines:
        asset = str(UUID(asset))
        qty = D(str(qty))
        if asset == str(UUID(target)) or asset in positions or not qty.is_finite() or qty <= 0:
            raise ValueError("Shared account inventory conflicts with ticket")
        number = format(qty, "f")
        positions[asset] = number.rstrip("0").rstrip(".") if "." in number else number
    if not positions:
        raise ValueError("Missing reconciled shared inventory")
    return sha256(json.dumps(sorted(positions.items())).encode()).hexdigest()


async def booked_inventory(db, book, target):
    rows = await db.execute(
        select(Holding.instrument_id, Holding.quantity).where(
            Holding.scope == book.scope,
            Holding.account_id == book.account_id,
            Holding.source_id == book.id,
            Holding.as_of_utc == book.as_of_utc,
        )
    )
    return inventory_digest(rows, target)


def funding_digest(risk, fee):
    """Detect corrections to the pinned capacity, even under the same snapshot id."""
    fields = [
        risk.funding_evidence_ref,
        risk.sector_caps,
        risk.existing_sector_usd,
        risk.pending_reserves,
    ]
    for n in (
        fee,
        risk.gross_exposure_usd,
        risk.equity_usd,
        risk.household_equity_usd,
        risk.settled_cash_usd,
        risk.remaining_heat_usd,
        risk.risk_fraction,
    ):
        if n is None:
            fields.append(None)
            continue
        s = format(n, "f")
        fields.append(s.rstrip("0").rstrip(".") if "." in s else s)
    return sha256(json.dumps(fields).encode()).hexdigest()
