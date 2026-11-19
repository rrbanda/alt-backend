"""Migrate only fresh, fixture-owned PostgreSQL databases; never downgrade a configured DB."""
import os
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

ROOT = Path(__file__).resolve().parents[1]


@pytest_asyncio.fixture
async def engine():
    raw = os.getenv("TEST_DATABASE_URL")
    if not raw:
        pytest.skip("Set TEST_DATABASE_URL to a dedicated local *_test database with CREATEDB")
    url = make_url(raw)
    if (url.drivername != "postgresql+asyncpg" or url.host not in {"localhost", "127.0.0.1", "::1"}
            or not (url.database or "").endswith("_test") or url.query):
        pytest.fail("Refusing unqualified TEST_DATABASE_URL")
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    name = "alt_test_" + uuid.uuid4().hex
    owned = False
    target = create_async_engine(url.set(database=name), poolclass=NullPool)
    try:
        async with admin.connect() as cx:
            assert await cx.scalar(text("select current_database()")) == url.database
            await cx.execute(text(f'CREATE DATABASE "{name}"'))
            owned = True
        def migrate(connection):
            assert connection.scalar(text("select current_database()")) == name
            cfg = Config(str(ROOT / "alembic.ini"))
            cfg.set_main_option("script_location", str(ROOT / "migrations"))
            cfg.attributes["connection"] = connection
            command.upgrade(cfg, "head")
        async with target.begin() as cx:
            await cx.run_sync(migrate)
        yield target
    finally:
        await target.dispose()
        if owned:
            async with admin.connect() as cx:
                await cx.execute(text(f'DROP DATABASE "{name}"'))
        await admin.dispose()


@pytest_asyncio.fixture
async def db(engine):
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session


@pytest_asyncio.fixture
async def db2(engine):
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
