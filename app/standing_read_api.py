"""Minimal local listener — read-only service with intelligence export.

No command routers, worker startup or desk credentials.
"""

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.routers import intelligence_export, paper_backend

app = FastAPI(title="ALT Paper reads + Intelligence Export", version="0.28.0")
app.include_router(paper_backend.router, prefix="/api/v1")
app.include_router(intelligence_export.router)


@app.get("/health", include_in_schema=False)
async def health() -> JSONResponse:
    """Public health check — no authentication required. Used by container health checks."""
    return JSONResponse({"status": "UP"})
