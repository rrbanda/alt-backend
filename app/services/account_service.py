"""Account management service — WP02."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.holding import Holding, TaxLot


async def list_accounts(session: AsyncSession, scope: str) -> list[Account]:
    result = await session.execute(
        select(Account).where(Account.scope == scope).order_by(Account.name)
    )
    return list(result.scalars().all())


async def enroll_account(
    session: AsyncSession,
    scope: str,
    type: str,
    name: str,
    broker_account_ref: str | None = None,
) -> Account:
    account = Account(
        id=str(uuid.uuid4()),
        scope=scope,
        type=type,
        name=name,
        broker_account_ref=broker_account_ref,
        sync_status="PENDING",
        connected_at=datetime.now(timezone.utc),
    )
    session.add(account)
    await session.flush()
    return account


async def request_sync(session: AsyncSession, account_id: str) -> Account:
    result = await session.execute(select(Account).where(Account.id == account_id))
    account = result.scalar_one_or_none()
    if not account:
        raise ValueError(f"Account {account_id} not found")
    account.sync_status = "PENDING"
    await session.flush()
    return account


async def disconnect_account(session: AsyncSession, account_id: str) -> Account:
    result = await session.execute(select(Account).where(Account.id == account_id))
    account = result.scalar_one_or_none()
    if not account:
        raise ValueError(f"Account {account_id} not found")
    account.sync_status = "DISCONNECTED"
    account.disconnected_at = datetime.now(timezone.utc)
    await session.flush()
    return account


async def list_tax_lots(session: AsyncSession, account_id: str) -> list[TaxLot]:
    result = await session.execute(
        select(TaxLot)
        .join(Holding, TaxLot.holding_id == Holding.id)
        .where(Holding.account_id == account_id)
    )
    return list(result.scalars().all())


async def list_equity_history(session: AsyncSession, account_id: str) -> list[Holding]:
    result = await session.execute(
        select(Holding)
        .where(Holding.account_id == account_id)
        .order_by(Holding.as_of_utc.desc())
    )
    return list(result.scalars().all())
