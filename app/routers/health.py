"""
Public liveness endpoint — BT5.

Anonymous. No private probe. No job start. No session, account, or broker detail.
Returns only process-up status.
"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str


@router.get("/health", response_model=HealthResponse)
async def liveness() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/api/v1/health", response_model=HealthResponse, operation_id="probeLiveness")
async def probe_liveness() -> HealthResponse:
    return HealthResponse(status="UP")
