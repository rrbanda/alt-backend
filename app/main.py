"""
FastAPI application factory and lifespan.

WP01 constraints:
- No scheduler start (C5 — topology unresolved)
- No broker client construction (broker keys absent → unavailable, not error)
- Migrations are a deployment step, not startup auto-run (be-alembic-patterns)
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.routers import health


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    # WP01: no scheduler, no broker client, no auto-migration
    yield
    # Teardown: nothing to close in WP01


def create_app() -> FastAPI:
    app = FastAPI(
        title="alt-backend",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )

    app.include_router(health.router)

    return app


app = create_app()
