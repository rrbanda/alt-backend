"""Dedicated standing-swing loop. No legacy mechanical entry or liquidation hook."""

import asyncio
import logging

from sqlalchemy import text

from app.brokers import momentum_updates as ws
from app.config import settings
from app.database import async_session_factory as sessions
from app.database import engine
from app.services import standing_swing as swing
from app.services.momentum_incident import flush
from app.services.standing_worker_identity import verify


async def main(*, on_lease=None, next_pulse=None):
    native = settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    swing.worker_binding(native)
    if (
        not native.endswith("7e7f")
        or not settings.PAPER_RANKED_PILOT_WORKER
        or settings.PAPER_SUCCESSOR_WORKER
    ):
        raise ValueError("PILOT_ACCOUNT_OR_MODE_CHANGED")
    async with sessions() as db:
        await verify(db)
    async with engine.connect() as lease:
        try:
            if not await lease.scalar(
                text("select pg_try_advisory_lock(hashtextextended(:k,0))"),
                {"k": "ranked-pilot:" + native},
            ):
                raise ValueError("PILOT_WORKER_ALREADY_RUNNING")
            await lease.commit()
            if on_lease is not None:
                await on_lease(lease)

            async def loop():
                while True:
                    if next_pulse is not None:
                        await next_pulse(lease)
                    try:
                        await flush(sessions)
                        async with sessions() as db:
                            desk = await db.scalar(
                                text(
                                    "select desk from standing_sleeves where scope=:s and native=:n"
                                ),
                                {"s": settings.gate_scope, "n": native},
                            )
                        await swing.tick(desk, native)
                    except Exception as e:
                        reason = (
                            str(e)
                            if isinstance(e, ValueError) and str(e).isupper() and len(str(e)) <= 100
                            else type(e).__name__
                        )
                        logging.error("Ranked Paper check blocked: %s", reason)
                    await ws.updates.wait(2)

            tasks = [asyncio.create_task(ws.listen(validation=True)), asyncio.create_task(loop())]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await lease.invalidate()


if __name__ == "__main__":
    asyncio.run(main())
