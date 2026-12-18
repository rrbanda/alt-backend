"""The worker loop keeps a strong reference to fire-and-forget tasks until they finish."""
from __future__ import annotations

import asyncio
import gc

from app import orb_worker


async def test_fire_and_forget_task_is_held_until_done() -> None:
    loop = asyncio.get_running_loop()
    old = loop.get_task_factory()
    loop.set_task_factory(orb_worker._strong_ref_task_factory)
    try:
        gate = asyncio.Event()
        ran: list[int] = []

        async def job() -> None:
            await gate.wait()
            ran.append(1)

        asyncio.create_task(job(), name="ff-job")  # no reference kept on purpose
        gc.collect()
        assert any(t.get_name() == "ff-job" for t in orb_worker._live_tasks)
        gate.set()
        for _ in range(3):
            await asyncio.sleep(0)
        assert ran == [1]
        assert not any(t.get_name() == "ff-job" for t in orb_worker._live_tasks)
    finally:
        loop.set_task_factory(old)
