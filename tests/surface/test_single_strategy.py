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
from app.config import settings
from app.services.ranked_opening import VERSION as _EXECUTION_VERSION
from app.services.standing_grant import _STRATEGY_VERSION as _GRANT_VERSION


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


def test_catalog_registry_does_not_grant_execution_authority():
    """Scan dispatch and execution authority are independently version-locked.

    Being in strategy_catalog.registry() authorizes scan dispatch only.
    The execution chain (ranked_opening.VERSION, standing_grant._STRATEGY_VERSION)
    is wired to session_scan.MOMENTUM directly, so adding a second strategy to the
    catalog cannot give it execution authority under ALT-MOM-01's grant.
    """
    reg = strategy_catalog.registry()
    assert list(reg) == [session_scan.MOMENTUM]
    assert reg[session_scan.MOMENTUM] is session_scan.scan
    assert _EXECUTION_VERSION == session_scan.MOMENTUM
    assert _GRANT_VERSION == session_scan.MOMENTUM
    hypothetical = "ALT-MOM-02.1.0.0"
    assert hypothetical != _EXECUTION_VERSION
    assert hypothetical != _GRANT_VERSION


async def test_registered_version_dispatches_scans_via_catalog(db, monkeypatch):
    """A second registered version is picked up by process_one via catalog dispatch,
    but its failed scan is recorded gracefully and it cannot satisfy the MOMENTUM
    execution chain.
    """
    for k, v in dict(
        ENVIRONMENT="paper",
        INSTALLATION_ID="fixture",
        OWNER_SUBJECT="fixture",
        TRADING_MODE=TradingMode.PAPER,
    ).items():
        monkeypatch.setattr(settings, k, v)

    fake_version = "ALT-TEST-99.0.0.0"

    async def _unavailable_scanner(db, user, req):
        raise HTTPException(503, {"error": "TEST_SCANNER_UNAVAILABLE"})

    original_registry = strategy_catalog.registry
    monkeypatch.setattr(
        strategy_catalog,
        "registry",
        lambda: {**original_registry(), fake_version: _unavailable_scanner},
    )

    now = datetime.now(UTC)
    await db.execute(
        text("insert into accounts(id,scope,type,name,sync_status) values('z',:s,'TAXABLE','t','SYNCED')"),
        dict(s=settings.gate_scope),
    )
    db.add(
        StrategyActivation(
            id="fake-act",
            scope=settings.gate_scope,
            account_id="z",
            actor="fixture",
            mode="PAPER",
            version=fake_version,
            active=True,
            revision=1,
            next_check=now,
        )
    )
    await db.flush()

    result = await activations.process_one(db, now)
    assert result is True

    run = await db.scalar(select(ActivationRun).where(ActivationRun.activation_id == "fake-act"))
    assert run is not None
    assert run.result["status"] == "FAILED"
    assert fake_version != _EXECUTION_VERSION
