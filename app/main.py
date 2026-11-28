"""
FastAPI application factory and lifespan — alt-backend.

WP01 constraints retained:
- No scheduler start (C5)
- No broker client construction at startup
- Migrations are a deployment step, not startup auto-run
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.routers import (
    accounts,
    alerts,
    audit_api,
    chat,
    controls,
    standing_controls,
    trading_controls,
    paper_backend,
    decision_replays,
    decision_contexts,
    employer_plans,
    health,
    home,
    household,
    intelligence_export,
    market,
    ops,
    orders,
    risk,
    strategies,
    tickets,
    trading,
)

_V1 = "/api/v1"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    # No scheduler, no broker client, no auto-migration (WP01/C5)
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="alt-backend",
        version="0.27.0",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )

    # Public (no auth)
    app.include_router(health.router)

    @app.exception_handler(HTTPException)
    async def safe_error(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return JSONResponse(status_code=exc.status_code, headers=exc.headers, content={
            "error": detail.get("error", "REQUEST_FAILED"),
            "message": detail.get("message", "The request could not be completed."),
        })

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic validation dumps can echo sensitive fields from the request.
        return JSONResponse(status_code=400, content={
            "error": "VALIDATION_ERROR", "message": "Invalid request fields."})

    # All authenticated routes under /api/v1
    for router in [
        accounts.router,
        decision_replays.router,
        decision_contexts.router,
        household.router,
        employer_plans.router,
        trading.router,
        tickets.router,
        orders.router,
        strategies.router,
        risk.router,
        controls.router,
        standing_controls.router,
        trading_controls.router,
        paper_backend.router,
        market.router,
        alerts.router,
        chat.router,
        home.router,
        audit_api.router,
        ops.router,
    ]:
        app.include_router(router, prefix=_V1)

    # Read-only intelligence export (no prefix — router defines its own full path)
    app.include_router(intelligence_export.router)

    return app


app = create_app()
