from collections.abc import Awaitable, Callable
from hashlib import sha256
from typing import Annotated

import rfc8785
from fastapi import Header, HTTPException
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User
from app.config import settings
from app.models.account import CommandResult

IntentKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]


def command_binding(user, operation, resource, key):
    return sha256(
        rfc8785.dumps([user.scope, settings.TRADING_MODE.value, user.id, operation, resource, key])
    ).hexdigest()


async def run_command(
    db: AsyncSession,
    user: User,
    operation: str,
    resource: str,
    key: str,
    terms: dict,
    work: Callable[[], Awaitable[dict]],
) -> dict:
    binding = command_binding(user, operation, resource, key)
    digest = sha256(rfc8785.dumps(terms)).hexdigest()
    created = await db.scalar(
        insert(CommandResult)
        .values(binding=binding, digest=digest)
        .on_conflict_do_nothing()
        .returning(CommandResult.binding)
    )
    row = await db.get(CommandResult, binding)
    assert row is not None
    if not created:
        if digest != row.digest:
            raise HTTPException(409, {"error": "IDEMPOTENCY_CONFLICT"})
        assert row.result is not None
        return row.result
    row.result = await work()
    await db.flush()
    return row.result
