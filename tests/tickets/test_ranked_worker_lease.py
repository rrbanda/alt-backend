"""A second ranked executor must fail before it reaches broker I/O."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from scripts import ranked_pilot_worker as worker


async def test_existing_postgres_lease_blocks_second_executor(engine, monkeypatch):
    native = "fixture-7e7f"
    monkeypatch.setattr(worker.settings, "MOMENTUM_VALIDATION_ACCOUNT_ID", native)
    monkeypatch.setattr(worker.settings, "PAPER_RANKED_PILOT_WORKER", True)
    monkeypatch.setattr(worker.settings, "PAPER_SUCCESSOR_WORKER", False)
    monkeypatch.setattr(worker.swing, "worker_binding", lambda _: None)
    monkeypatch.setattr(worker, "verify", AsyncMock())
    monkeypatch.setattr(worker, "engine", engine)
    monkeypatch.setattr(worker, "sessions", async_sessionmaker(engine))
    listener = AsyncMock()
    monkeypatch.setattr(worker.ws, "listen", listener)
    async with engine.connect() as owner:
        await owner.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:k,0))"),
            {"k": "ranked-pilot:" + native},
        )
        with pytest.raises(ValueError, match="PILOT_WORKER_ALREADY_RUNNING"):
            await worker.main()
    listener.assert_not_awaited()
