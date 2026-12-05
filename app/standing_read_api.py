"""Minimal local listener — read-only service with intelligence export.

No command routers, worker startup or desk credentials.
"""

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.database import async_session_factory
from app.routers import intelligence_export, paper_backend

app = FastAPI(title="ALT Paper reads + Intelligence Export", version="0.28.0")
app.include_router(paper_backend.router, prefix="/api/v1")
app.include_router(intelligence_export.router)


@app.get("/health", include_in_schema=False)
async def health() -> JSONResponse:
    """Liveness check — process up. Used by container runtime for restart decisions."""
    return JSONResponse({"status": "UP"})


@app.get("/health/ready", include_in_schema=False)
async def health_ready() -> JSONResponse:
    """Readiness check — verifies PostgreSQL is reachable and accepting queries.

    Returns 200 {"status": "ok"} when healthy.
    Returns 503 {"status": "degraded"} when PostgreSQL is unreachable.
    No authentication required — safe to call from monitoring systems.
    """
    try:
        async with async_session_factory() as db:
            await db.execute(text("SELECT 1"))
        return JSONResponse({"status": "ok", "database": "ready"})
    except Exception as exc:
        return JSONResponse(
            {"status": "degraded", "database": "unavailable", "detail": str(exc)[:120]},
            status_code=503,
        )
