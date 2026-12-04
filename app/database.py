"""
Async SQLAlchemy engine and session factory.

Conflict C1: services flush but never commit the caller's session.
Entry-point (route / worker) is the sole commit owner.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_pre_ping=True,     # validate connections before use
    pool_size=10,           # base pool: orb-worker + API + reader concurrent sessions
    max_overflow=5,         # allow burst to 15 total connections
    pool_timeout=5,         # raise after 5s if no connection available
    pool_recycle=1800,      # recycle connections after 30 min to avoid stale conn errors
)

async_session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,  # services call flush() explicitly; no implicit flush surprises
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency. The entry point owns commit/rollback; services must not."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
