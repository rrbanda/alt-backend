"""
FastAPI application factory and lifespan — alt-backend.

WP01 constraints retained:
- No scheduler start (C5)
- No broker client construction at startup
- Migrations are a deployment step, not startup auto-run
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

# ---------------------------------------------------------------------------
# Structlog — configure once at import time.
# JSON in production, colored console in development.
# Existing logging.getLogger(__name__) calls are captured automatically
# via structlog.stdlib.LoggerFactory — zero changes needed to existing code.
# ---------------------------------------------------------------------------
_IS_DEV = os.getenv("ENVIRONMENT", "paper") == "development"

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.ExtraAdder(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.dev.ConsoleRenderer() if _IS_DEV else structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.stdlib.BoundLogger,
    context_class=dict,
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

from app.routers import (  # noqa: E402  — must import after structlog.configure()
    accounts,
    alerts,
    audit_api,
    chat,
    controls,
    decision_contexts,
    decision_replays,
    employer_plans,
    health,
    home,
    household,
    intelligence_export,
    live,
    market,
    ops,
    orders,
    paper_backend,
    risk,
    standing_controls,
    strategies,
    tickets,
    trading,
    trading_controls,
)

_V1 = "/api/v1"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    # No scheduler, no broker client, no auto-migration (WP01/C5)
    yield


_log = structlog.get_logger(__name__)


def create_app() -> FastAPI:
    _is_dev = os.getenv("ENVIRONMENT", "paper") == "development"
    app = FastAPI(
        title="alt-backend",
        version="0.27.0",
        lifespan=lifespan,
        docs_url="/docs" if _is_dev else None,
        redoc_url="/redoc" if _is_dev else None,
    )

    _cors_origins = [
        o.strip()
        for o in os.getenv("CORS_ALLOW_ORIGINS", "http://localhost:3000").split(",")
        if o.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "OPTIONS"],
        allow_headers=["X-API-Key", "Authorization", "Content-Type"],
    )

    @app.middleware("http")
    async def request_logging_middleware(request: Request, call_next):
        """Attach a request_id to every log line within this request."""
        structlog.contextvars.clear_contextvars()
        request_id = str(uuid.uuid4())[:8]
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
        )
        t0 = time.monotonic()
        response = await call_next(request)
        ms = round((time.monotonic() - t0) * 1000)
        structlog.contextvars.bind_contextvars(status=response.status_code, ms=ms)
        # Skip health/metrics polling to avoid log noise
        if request.url.path not in ("/health", "/api/v1/health"):
            _log.info("http_request")
        response.headers["X-Request-Id"] = request_id
        return response

    # Public (no auth)
    app.include_router(health.router)

    @app.exception_handler(HTTPException)
    async def safe_error(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return JSONResponse(
            status_code=exc.status_code,
            headers=exc.headers,
            content={
                "error": detail.get("error", "REQUEST_FAILED"),
                "message": detail.get("message", "The request could not be completed."),
            },
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic validation dumps can echo sensitive fields from the request.
        return JSONResponse(
            status_code=400,
            content={"error": "VALIDATION_ERROR", "message": "Invalid request fields."},
        )

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        _log.exception("unhandled_error path=%s", request.url.path)
        return JSONResponse(
            status_code=500,
            content={"error": "INTERNAL_ERROR", "detail": "An unexpected error occurred"},
        )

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

    # Live data — real-time Alpaca proxy for dashboard polling (no prefix — router defines path)
    app.include_router(live.router)

    # Prometheus metrics — /metrics endpoint (anonymous; scrape from internal network only)
    try:
        from prometheus_fastapi_instrumentator import Instrumentator

        Instrumentator(
            should_group_status_codes=True,
            should_ignore_untemplated=True,
            excluded_handlers=["/health", "/api/v1/health", "/metrics"],
        ).instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)
    except ImportError:
        _log.warning("prometheus_fastapi_instrumentator not installed — /metrics unavailable")

    return app


app = create_app()
