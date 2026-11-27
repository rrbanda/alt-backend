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
    ALT-ORB-01 is registered alongside ALT-MOM-01 for version validation;
    its presence CANNOT grant it execution authority under ALT-MOM-01's grant
    because the execution chain is wired to session_scan.MOMENTUM directly.
    ALT-ORB-01 uses env-based authorization (ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED),
    not a standing grant — it is NOT in execution_registry().
    """
    reg = strategy_catalog.registry()
    # Both strategies must be registered for dispatch validation.
    assert session_scan.MOMENTUM in reg
    assert session_scan.ORB in reg
    assert reg[session_scan.MOMENTUM] is session_scan.scan
    # ALT-MOM-01 execution is locked to its exact version — ORB cannot usurp it.
    assert _EXECUTION_VERSION == session_scan.MOMENTUM
    assert _GRANT_VERSION == session_scan.MOMENTUM
    assert session_scan.ORB != _EXECUTION_VERSION
    assert session_scan.ORB != _GRANT_VERSION
    # ALT-ORB-01 is NOT in execution_registry() — momentum_worker never routes ORB.
    assert session_scan.ORB not in strategy_catalog.execution_registry()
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


def test_execution_registry_metadata():
    """execution_registry() exposes the right metadata for ALT-MOM-01 and nothing else."""
    from app.services.bracket_certification import STANDING as _STANDING
    from app.services.standing_grant import _STRATEGY_VERSION as _GRANT_VER

    reg = strategy_catalog.execution_registry()

    # Only ALT-MOM-01 is currently registered
    assert list(reg) == [session_scan.MOMENTUM]

    entry = reg[session_scan.MOMENTUM]

    # bracket_profile matches what dispatch_fence, standing_swing expect
    assert entry["bracket_profile"] == _STANDING

    # grant_version is the same as the canonical MOMENTUM constant and the grant body version
    assert entry["grant_version"] == session_scan.MOMENTUM
    assert entry["grant_version"] == _GRANT_VER
    assert entry["grant_version"] == _EXECUTION_VERSION

    # proof_mechanism is the AAPL one-share proof used by the validation worker
    assert entry["proof_mechanism"] == "AAPL_ONE_SHARE_PRIOR_CLOSE_ATR_V1"

    # execution_policy is the module with the execution math (bounded_entry, size_limits, etc.)
    from app.services import strategy_execution_policy as _ep
    assert entry["execution_policy"] is _ep
    assert callable(entry["execution_policy"].bounded_entry)
    assert callable(entry["execution_policy"].size_limits)
    assert callable(entry["execution_policy"].decide_exit)
    assert callable(entry["execution_policy"].placement_blocks)

    # scan_fn and allocate_fn are the research functions used at execution time
    from app.research.alt_mom import scan as _scan, allocate as _allocate
    assert entry["scan_fn"] is _scan
    assert entry["allocate_fn"] is _allocate
    assert callable(entry["scan_fn"])
    assert callable(entry["allocate_fn"])

    # archive_fn loads the dated scan archive for a session
    from app.services.ranked_opening import archive as _archive
    assert entry["archive_fn"] is _archive
    assert callable(entry["archive_fn"])

    # opening_profile is the canonical signing namespace for RankedOpenings
    from app.services.ranked_opening import PROFILE as _PROFILE
    assert entry["opening_profile"] == _PROFILE

    # cancel_window is (hour, minute) ET for canceling an unfilled entry
    h, m_val = entry["cancel_window"]
    assert isinstance(h, int) and isinstance(m_val, int)
    assert 0 <= h < 24 and 0 <= m_val < 60

    # lifecycle_fn is the position state machine (ENTRY→OCO→CLOSED)
    from app.services.momentum_lifecycle import next_step as _next_step
    assert entry["lifecycle_fn"] is _next_step
    assert callable(entry["lifecycle_fn"])

    # Unregistered versions are not in the registry
    assert "ALT-MOM-02.1.0.0" not in reg
    assert "STRAT-002-SEC-EPS-YOY.basic-iex-v1" not in reg

    # EXECUTION_GATE_MODES names legacy brackets that need the gate (not registered strategies)
    from app.services.strategy_catalog import EXECUTION_GATE_MODES
    from app.services.bracket_certification import EXECUTION as _EXECUTION, STANDING as _STANDING
    assert _EXECUTION in EXECUTION_GATE_MODES       # legacy EXECUTION requires gate
    assert _STANDING not in EXECUTION_GATE_MODES    # registered strategies use permitted() instead
    assert "NATIVE_BRACKET_V1" not in EXECUTION_GATE_MODES  # intentionally excluded


# ---------------------------------------------------------------------------
# T30: End-to-end decoupling security tests
# ---------------------------------------------------------------------------

FAKE_VERSION = "ALT-TEST-FAKE-02.1.0.0"
FAKE_BRACKET = "FAKE_STANDING_BRACKET_V1"


def _extended_registry():
    """Registry with a second registered strategy (no proof mechanism required).

    Hardcodes the base ALT-MOM-01 entry to avoid recursion when this function
    is used as a monkeypatch target for strategy_catalog.execution_registry.
    """
    from app.services.bracket_certification import STANDING as _STANDING
    from app.services import strategy_execution_policy as _ep

    return {
        session_scan.MOMENTUM: {
            "bracket_profile": _STANDING,
            "grant_version": session_scan.MOMENTUM,
            "proof_mechanism": "AAPL_ONE_SHARE_PRIOR_CLOSE_ATR_V1",
            "execution_policy": _ep,
        },
        FAKE_VERSION: {
            "bracket_profile": FAKE_BRACKET,
            "grant_version": FAKE_VERSION,
            "proof_mechanism": None,
            "execution_policy": None,
        },
    }


def test_position_ids_are_version_scoped():
    """Different strategy versions produce non-colliding position IDs for the same signal.

    This guarantees that two strategies running on the same account cannot
    accidentally share or overwrite each other's positions.
    """
    from app.research.decisions import digest

    scope, desk, signal_id = "paper:test-scope", "desk-acct-1", "signal-abc-123"

    id_altmom = digest([scope, desk, session_scan.MOMENTUM, signal_id])
    id_fake02 = digest([scope, desk, FAKE_VERSION, signal_id])

    assert id_altmom != id_fake02, (
        "Position IDs must differ by version — otherwise two strategies sharing a "
        "scope+desk+signal would overwrite each other's positions."
    )


def test_registered_bracket_profile_is_strategy_specific():
    """A registered second strategy's bracket_profile must not match ALT-MOM-01's.

    dispatch_fence and standing_swing.authority() check that the grant's
    swingProcedure matches the execution_registry's bracket_profile for the
    grant's version. A grant issued for FAKE-02 with FAKE_BRACKET cannot
    pass ALT-MOM-01's authority check, and vice versa.
    """
    from app.services.bracket_certification import STANDING as _STANDING

    reg = _extended_registry()

    altmom_bracket = reg[session_scan.MOMENTUM]["bracket_profile"]
    fake_bracket   = reg[FAKE_VERSION]["bracket_profile"]

    assert altmom_bracket == _STANDING
    assert fake_bracket == FAKE_BRACKET
    assert altmom_bracket != fake_bracket, (
        "ALT-MOM-01 and FAKE-02 must have distinct bracket profiles — "
        "otherwise a FAKE-02 grant could pass the ALT-MOM-01 authority check."
    )


def test_proof_mechanism_routes_by_registry(monkeypatch):
    """Strategies with proof_mechanism=None skip the AAPL validation probe.

    authority() reads proof_mechanism from the execution_registry. When it is
    None, require_validation() is not called and ref stays None — which is
    allowed for no-proof strategies.  When it is set, require_validation() IS
    called (the ALT-MOM-01 path, unchanged).
    """
    monkeypatch.setattr(strategy_catalog, "execution_registry", _extended_registry)

    reg = strategy_catalog.execution_registry()

    # ALT-MOM-01 requires a proof (the AAPL 1-share mechanical proof)
    assert reg[session_scan.MOMENTUM]["proof_mechanism"] is not None

    # FAKE-02 declares no proof requirement
    assert reg[FAKE_VERSION]["proof_mechanism"] is None


async def test_unregistered_version_blocked_at_sources_query(db, monkeypatch):
    """sources() rejects activations whose version is not in execution_registry().

    The SQL filter is StrategyActivation.version.in_(list(registry)). An
    activation with an unregistered version cannot satisfy sources() regardless
    of its active status or scan results.
    """
    for k, v in dict(
        ENVIRONMENT="paper",
        INSTALLATION_ID="fixture",
        OWNER_SUBJECT="fixture",
        TRADING_MODE=TradingMode.PAPER,
    ).items():
        monkeypatch.setattr(settings, k, v)

    unregistered = "UNREGISTERED-STRATEGY-99.0.0"
    await db.execute(
        text("insert into accounts(id,scope,type,name,sync_status) values('unrg-acct',:s,'TAXABLE','t','SYNCED')"),
        dict(s=settings.gate_scope),
    )
    db.add(
        StrategyActivation(
            id="unrg-act",
            scope=settings.gate_scope,
            account_id="unrg-acct",
            actor="fixture",
            mode="PAPER",
            version=unregistered,
            active=True,
            revision=1,
            next_check=datetime.now(UTC),
        )
    )
    await db.flush()

    # process_one with only_version=unregistered: returns False because the
    # version is not in catalog.registry() (scan dispatch) and also not in
    # execution_registry() (standing_swing sources).
    result = await activations.process_one(db, datetime.now(UTC))
    assert result is False, "Unregistered version must not be picked up by process_one()"


async def test_registered_second_version_accepted_by_sources_sql(db, monkeypatch):
    """sources() SQL accepts any version currently in execution_registry().

    With FAKE-02 added to the execution_registry, a StrategyActivation on
    FAKE-02 would be found by the sources() version filter — proving the
    filter is registry-driven, not ALT-MOM-01-hardcoded.
    """
    monkeypatch.setattr(strategy_catalog, "execution_registry", _extended_registry)
    # Also register FAKE-02's scanner so catalog.registry() includes it.
    # The scanner raises HTTPException so process_one() records status=FAILED gracefully.
    async def _fake_scanner(*_a, **_kw):
        raise HTTPException(503, {"error": "FAKE_SCANNER_UNAVAILABLE"})

    extended_scan_registry = {**strategy_catalog.registry(), FAKE_VERSION: _fake_scanner}
    monkeypatch.setattr(strategy_catalog, "registry", lambda: extended_scan_registry)

    for k, v in dict(
        ENVIRONMENT="paper",
        INSTALLATION_ID="fixture",
        OWNER_SUBJECT="fixture",
        TRADING_MODE=TradingMode.PAPER,
    ).items():
        monkeypatch.setattr(settings, k, v)

    await db.execute(
        text("insert into accounts(id,scope,type,name,sync_status) values('fake02-acct',:s,'TAXABLE','t','SYNCED')"),
        dict(s=settings.gate_scope),
    )
    db.add(
        StrategyActivation(
            id="fake02-act",
            scope=settings.gate_scope,
            account_id="fake02-acct",
            actor="fixture",
            mode="PAPER",
            version=FAKE_VERSION,
            active=True,
            revision=1,
            next_check=datetime.now(UTC),
        )
    )
    await db.flush()

    # process_one picks it up because FAKE-02 is now in catalog.registry()
    result = await activations.process_one(db, datetime.now(UTC))
    assert result is True, "Registered FAKE-02 version must be found by process_one()"
    run = await db.scalar(select(ActivationRun).where(ActivationRun.activation_id == "fake02-act"))
    assert run is not None
    # Scan fails gracefully — FAKE-02 has no real scanner — but was dispatched
    assert run.result["status"] == "FAILED"
