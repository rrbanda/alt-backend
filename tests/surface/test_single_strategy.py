"""Retirement is enforced below discovery, including for stored legacy selections."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text
from fastapi import HTTPException

from app.auth import User
from app.config import TradingMode, settings
from app.main import create_app
from app.models.strategy import ActivationRun, StrategyActivation
from app.services import activations, session_scan, strategy_catalog


def test_legacy_writers_absent_and_product_reads_present():
    paths = create_app().openapi()["paths"]
    assert all(
        not any(
            word in path
            for word in (
                "STRAT-003-ORB",
                "strategy-runs",
                "paper-orders",
                "/internal/hermes",
                "claim-manual",
            )
        )
        for path in paths
    )
    assert "post" not in paths["/api/v1/trading/accounts/{account_id}/ranked-openings"]
    assert "/api/v1/tickets/{ticket_id}/authorize" not in paths
    for path in (
        "/api/v1/household",
        "/api/v1/accounts",
        "/api/v1/trading/watchlist",
        "/api/v1/employer-plans/{account_id}/menu",
    ):
        # FastAPI and the candidate contract use different path parameter names.
        import re

        norm = lambda p: re.sub(r"\{[^}]+\}", "{}", p)
        assert norm(path) in {norm(x) for x in paths}


async def test_retired_due_row_never_runs(db, monkeypatch):
    for k, v in dict(
        ENVIRONMENT="paper",
        INSTALLATION_ID="fixture",
        OWNER_SUBJECT="fixture",
        TRADING_MODE=TradingMode.PAPER,
    ).items():
        monkeypatch.setattr(settings, k, v)
    now = datetime.now(UTC)
    await db.execute(
        text("""insert into accounts(id,scope,type,name,sync_status)
        values('d',:s,'TAXABLE','fixture','SYNCED')"""),
        dict(s=settings.gate_scope),
    )
    legacy = "STRAT-002-SEC-EPS-YOY.basic-iex-v1"
    db.add(
        StrategyActivation(
            id="old",
            scope=settings.gate_scope,
            account_id="d",
            actor="fixture",
            mode="PAPER",
            version=legacy,
            active=True,
            revision=1,
            next_check=now,
        )
    )
    await db.flush()
    assert await activations.process_one(db, now) is False
    assert await db.scalar(select(ActivationRun.id)) is None
    assert [s["version"] for s in strategy_catalog.versions()] == [session_scan.MOMENTUM]
    with pytest.raises(HTTPException, match="UNKNOWN_STRATEGY_VERSION"):
        await session_scan.scan(
            db,
            User("fixture", None, settings.gate_scope),
            session_scan.ScanRequest(strategyVersion=legacy, session=now.date()),
        )
