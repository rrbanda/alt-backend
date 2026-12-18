"""
Health endpoints — liveness and readiness.

Liveness (/health, /api/v1/health): anonymous, always fast, never touches DB or broker.
  Used by container runtime to decide whether to restart the process.

Readiness (/api/v1/health/ready): checks DB connectivity and Alpaca reachability.
  Used by load balancers to decide whether to route traffic. Requires AGENT_API_KEY.
  Returns 503 when any dependency is unhealthy so the caller can back off.
"""

from __future__ import annotations

import secrets
from typing import Any

import httpx
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str


class ReadinessResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    checks: dict[str, Any]


@router.get("/health", response_model=HealthResponse)
async def liveness() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/api/v1/health", response_model=HealthResponse, operation_id="probeLiveness")
async def probe_liveness() -> HealthResponse:
    return HealthResponse(status="UP")


@router.get("/api/v1/health/ready", operation_id="probeReadiness")
async def probe_readiness(x_api_key: str | None = Header(None, alias="X-API-Key")) -> JSONResponse:
    """Deep readiness check — verifies DB and Alpaca are reachable.

    Returns 200 when all dependencies healthy, 503 when any are down.
    Auth-gated to prevent external enumeration of internal service state.
    """
    agent_key = getattr(settings, "AGENT_API_KEY", "") or ""
    if agent_key:
        supplied = x_api_key or ""
        if not supplied or not secrets.compare_digest(supplied.encode(), agent_key.encode()):
            raise HTTPException(401, {"error": "UNAUTHORIZED"})

    checks: dict[str, Any] = {}
    healthy = True

    # DB check
    try:
        async with async_session_factory() as db:
            await db.execute(text("SELECT 1"))
        checks["database"] = {"status": "ok"}
    except Exception as exc:  # noqa: BLE001 — health probe reports any DB failure in the payload
        checks["database"] = {"status": "error", "detail": str(exc)[:100]}
        healthy = False

    # Alpaca check (only if keys configured)
    if settings.ALPACA_KEY_ID and settings.ALPACA_SECRET_KEY:
        try:
            async with httpx.AsyncClient(timeout=2) as c:  # 2s — readiness must be fast
                r = await c.get(
                    f"{settings.ALPACA_BASE_URL}/v2/account",
                    headers={
                        "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
                        "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
                    },
                )
            if r.status_code == 200:
                checks["alpaca"] = {"status": "ok"}
            else:
                checks["alpaca"] = {"status": "error", "http_status": r.status_code}
                healthy = False
        except Exception as exc:  # noqa: BLE001 — health probe reports any broker failure in the payload
            checks["alpaca"] = {"status": "error", "detail": str(exc)[:100]}
            healthy = False
    else:
        checks["alpaca"] = {"status": "not_configured"}

    status = "ok" if healthy else "degraded"
    return JSONResponse(
        status_code=200 if healthy else 503,
        content=ReadinessResponse(status=status, checks=checks).model_dump(),
    )
