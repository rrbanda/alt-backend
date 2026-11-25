"""Fresh process, unknown broker acknowledgment. Only the disposable restore is accepted."""

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
from sqlalchemy import text

from app import momentum_worker
from app.brokers import momentum_updates
from app.config import settings
from app.database import async_session_factory as sessions


async def main():
    assert settings.DATABASE_URL == "postgresql+asyncpg://alt_paper_executor@127.0.0.1/scenario"
    assert not settings.ALPACA_KEY_ID and not settings.ALPACA_SECRET_KEY
    assert not any(
        l.split()[1] == "00000000" for l in Path("/proc/net/route").read_text().splitlines()[1:]
    )
    async with sessions() as db:
        ref, client = (
            await db.execute(text("select ref,client from validation_once_attempts"))
        ).one()
    momentum_updates.updates.changed(True, settings.MOMENTUM_VALIDATION_ACCOUNT_ID)

    async def read(p, claims, at):
        assert p["id"] == ref and list(claims) == [client]
        raise httpx.ReadTimeout("fixture: exact-client lookup remains unverified")

    async def no_write(*args):
        raise AssertionError("restarted executor attempted another submission")

    await momentum_worker.cycle(
        ref,
        sessions=sessions,
        transport=SimpleNamespace(sample=read, send=no_write),
        clock=lambda: datetime.fromisoformat(os.environ["FIXTURE_AT"]).astimezone(UTC),
    )
    async with sessions() as db:
        assert (
            await db.execute(
                text("""select state,(select count(*) from momentum_writes
          where position_id=:r) from momentum_run_positions where id=:r"""),
                {"r": ref},
            )
        ).one() == ("RECONCILE", 1)
    print("separate process: unknown exact lookup, one original entry claim, zero dispatches")


if __name__ == "__main__":
    asyncio.run(main())
