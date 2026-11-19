"""Scoped statement imports. Matching a statement total is not broker verification."""

import hashlib
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.book_snapshot import BookSnapshot
from app.models.holding import Holding


def _number(raw: Any) -> Decimal:
    if not isinstance(raw, (int, str, Decimal)) or isinstance(raw, bool):
        raise ValueError("Expected an exact statement decimal")
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("Invalid statement decimal") from exc
    if not value.is_finite() or value < 0 or value >= Decimal("1e20"):
        raise ValueError("Non-finite, negative or out-of-range statement decimal")
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -18:
        raise ValueError("Statement value exceeds storage precision")
    return value


def _statement_id(
    scope: str,
    account: str,
    source: str,
    digest: str,
    kind: str,
    observed: datetime,
    total: Decimal | None,
    rows: list[dict[str, Any]],
) -> str:
    if not source.strip() or not digest.strip() or observed.utcoffset() is None:
        raise ValueError("Source, file digest and dated observation required")
    if kind not in {"FULL", "DELTA"} or not rows:
        raise ValueError("Explicit coverage and statement holdings required")
    if kind == "FULL" and total is None:
        raise ValueError("FULL statement requires a control total")
    instruments: dict[str, list[str | None]] = {}
    with localcontext() as ctx:
        ctx.prec = 90
        observed_total = Decimal(0)
        for row in rows:
            instrument = row.get("instrument_id")
            if (
                not isinstance(instrument, str)
                or not instrument.strip()
                or instrument in instruments
            ):
                raise ValueError("Missing or ambiguous instrument")
            quantity = _number(row.get("quantity"))
            basis = _number(row.get("cost_basis"))
            # Acquisition cost is not a statement valuation.
            price = row.get("current_price")
            value = row.get("market_value")
            if value is None and price is None:
                raise ValueError("Statement market value or observed price required")
            amount = _number(value) if value is not None else quantity * _number(price)
            if price is not None and quantity * _number(price) != amount:
                raise ValueError("Conflicting statement price and market value")
            observed_total += amount
            instruments[instrument] = [
                str(quantity.normalize()),
                str(basis.normalize()),
                str(amount.normalize()),
                row.get("classification"),
                row.get("display_ticker"),
            ]
        if total is not None and _number(total) != observed_total:
            raise ValueError("Statement control total mismatch")
        packet = [
            scope,
            account,
            source,
            digest,
            kind,
            observed.astimezone(UTC).isoformat(),
            str(total.normalize()) if total is not None else None,
            instruments,
        ]
        return hashlib.sha256(json.dumps(packet, sort_keys=True).encode()).hexdigest()


async def _lock_account(session: AsyncSession, scope: str, account_id: str) -> None:
    account = await session.scalar(
        select(Account.id)
        .where(
            Account.scope == scope,
            Account.id == account_id,
        )
        .with_for_update()
    )
    if account is None:
        raise ValueError("Account not found")


async def stage_import(
    session: AsyncSession,
    scope: str,
    account_id: str,
    source_id: str,
    file_digest: str,
    snapshot_type: str,
    as_of_utc: datetime,
    control_total: Decimal | None,
    holdings_data: list[dict[str, Any]],
) -> BookSnapshot:
    snapshot_id = _statement_id(
        scope,
        account_id,
        source_id,
        file_digest,
        snapshot_type,
        as_of_utc,
        control_total,
        holdings_data,
    )
    await _lock_account(session, scope, account_id)
    existing = await session.scalar(
        select(BookSnapshot).where(
            BookSnapshot.scope == scope,
            BookSnapshot.account_id == account_id,
            BookSnapshot.source_id == source_id,
            BookSnapshot.file_digest == file_digest,
        )
    )
    if existing:
        if existing.id != snapshot_id:
            raise ValueError("Conflicting payload for staged digest")
        return existing
    snapshot = BookSnapshot(
        id=snapshot_id,
        scope=scope,
        account_id=account_id,
        source_id=source_id,
        file_digest=file_digest,
        snapshot_type=snapshot_type,
        as_of_utc=as_of_utc,
        received_utc=datetime.now(UTC),
        effective_utc=as_of_utc,
        control_total=control_total,
        matched=False,
    )
    session.add(snapshot)
    await session.flush()
    return snapshot


async def confirm_import(
    session: AsyncSession,
    snapshot_id: str,
    holdings_data: list[dict[str, Any]],
    *,
    scope: str,
    account_id: str,
    expected_prior_id: str | None,
) -> BookSnapshot:
    await _lock_account(session, scope, account_id)
    snapshot = await session.scalar(
        select(BookSnapshot).where(
            BookSnapshot.id == snapshot_id,
            BookSnapshot.scope == scope,
            BookSnapshot.account_id == account_id,
        )
    )
    if snapshot is None:
        raise ValueError("Snapshot not found")
    if snapshot.snapshot_type != "FULL":
        raise ValueError("Delta merge and attribution are not qualified")
    total = _number(snapshot.control_total)
    if (
        _statement_id(
            scope,
            account_id,
            snapshot.source_id,
            snapshot.file_digest,
            snapshot.snapshot_type,
            snapshot.as_of_utc,
            total,
            holdings_data,
        )
        != snapshot.id
    ):
        raise ValueError("Rows do not match the staged statement")
    if snapshot.matched:
        return snapshot
    result = await session.execute(
        select(BookSnapshot).where(
            BookSnapshot.scope == scope,
            BookSnapshot.account_id == account_id,
            BookSnapshot.matched.is_(True),
            BookSnapshot.superseded_by.is_(None),
        )
    )
    prior = result.scalar_one_or_none()
    if (prior.id if prior else None) != expected_prior_id:
        raise ValueError("Current book revision changed")
    if prior and (prior.source_id != snapshot.source_id or prior.as_of_utc >= snapshot.as_of_utc):
        raise ValueError("Conflicting source or observation time")
    for row in holdings_data:
        session.add(
            Holding(
                id=str(uuid.uuid4()),
                scope=scope,
                account_id=account_id,
                instrument_id=row["instrument_id"],
                display_ticker=row.get("display_ticker"),
                quantity=_number(row["quantity"]),
                cost_basis=_number(row["cost_basis"]),
                as_of_utc=snapshot.as_of_utc,
                source_id=snapshot.id,
                classification=row.get("classification"),
            )
        )
    if prior:
        prior.superseded_by = snapshot.id
    snapshot.matched = True
    await session.flush()
    return snapshot
