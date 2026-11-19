"""
Test fixtures for WP01 platform tests.

Uses a disposable PostgreSQL database via DATABASE_URL env var.
Never substitutes ORM create_all for migration tests (be-testing-python).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://alt:alt@localhost:5432/alt_backend_test",
)


@pytest_asyncio.fixture(scope="session")
async def engine():
    """Create engine and apply migrations via Alembic against the test DB."""
    eng = create_async_engine(TEST_DB_URL, echo=False)

    # Apply all migrations to a clean schema — matches production deployment
    alembic_url = TEST_DB_URL.replace("+asyncpg", "")
    subprocess.run(
        ["alembic", "-x", f"sqlalchemy.url={TEST_DB_URL}", "upgrade", "head"],
        check=True,
        cwd=os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    )

    yield eng

    # Teardown: drop all tables via Alembic downgrade
    subprocess.run(
        ["alembic", "-x", f"sqlalchemy.url={TEST_DB_URL}", "downgrade", "base"],
        check=True,
        cwd=os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    )
    await eng.dispose()


@pytest_asyncio.fixture
async def db(engine) -> AsyncGenerator[AsyncSession, None]:
    """Provide a fresh session per test; rolls back after each test."""
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
        await session.rollback()


@pytest_asyncio.fixture
async def db2(engine) -> AsyncGenerator[AsyncSession, None]:
    """Second independent session for two-session visibility tests."""
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
        await session.rollback()
