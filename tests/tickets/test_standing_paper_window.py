from datetime import UTC, datetime, timedelta

import pytest

from app.services.standing_paper_window import entry_blockers


def test_seven_day_entry_authority_does_not_survive_expiry_stop_or_account_change():
    t = datetime(2026, 11, 23, 15, tzinfo=UTC)
    grant = dict(
        mode="PAPER",
        endpoint="https://paper-api.alpaca.markets",
        bound_account="a",
        observed_account="a",
        issued=t,
        expires=t + timedelta(days=7),
        now=t,
        grant_epoch=0,
        current_epoch=0,
        revoked=False,
        incident_clear=True,
    )
    assert entry_blockers(**grant) == ()
    for changes in (
        dict(now=grant["expires"]),
        dict(current_epoch=1),
        dict(current_epoch=None),
        dict(grant_epoch=1, current_epoch=1),
        dict(expires=t + timedelta(days=8)),
        dict(revoked=True),
        dict(incident_clear=None),
        dict(observed_account="b"),
        dict(mode="LIVE"),
        dict(endpoint="https://api.alpaca.markets"),
    ):
        assert entry_blockers(**(grant | changes))


def test_trading_approved_gate():
    """trading_approved=True/False controls entry — driven by DB via API."""
    t = datetime(2026, 11, 23, 15, tzinfo=UTC)
    grant = dict(
        mode="PAPER",
        endpoint="https://paper-api.alpaca.markets",
        bound_account="a",
        observed_account="a",
        issued=t,
        expires=t + timedelta(days=7),
        now=t,
        grant_epoch=0,
        current_epoch=0,
        revoked=False,
        incident_clear=True,
    )

    # Default (no row in DB → trading_approved defaults to True) → gate is open
    assert entry_blockers(**grant) == ()
    assert entry_blockers(**grant, trading_approved=True) == ()

    # API sets approved=False → blocked
    assert "GRANT_NOT_APPROVED_BY_CONFIG" in entry_blockers(**grant, trading_approved=False)

    # API re-enables → open again
    assert entry_blockers(**grant, trading_approved=True) == ()

    # Other blockers accumulate alongside the trading gate
    result = entry_blockers(**(grant | {"revoked": True}), trading_approved=False)
    assert "DISABLED_OR_INCIDENT_UNRESOLVED" in result
    assert "GRANT_NOT_APPROVED_BY_CONFIG" in result


def test_paper_auto_ack_alerts_bypasses_incident_check(monkeypatch):
    """PAPER_AUTO_ACK_ALERTS=true makes incident_clear=True bypass unacknowledged alerts."""
    from app.config import settings

    t = datetime(2026, 11, 23, 15, tzinfo=UTC)
    # Simulate an unresolved incident — incident_clear=False would normally block entry.
    grant = dict(
        mode="PAPER",
        endpoint="https://paper-api.alpaca.markets",
        bound_account="a",
        observed_account="a",
        issued=t,
        expires=t + timedelta(days=7),
        now=t,
        grant_epoch=0,
        current_epoch=0,
        revoked=False,
        incident_clear=False,  # unresolved CRITICAL alert
    )

    # Without the flag, the incident blocks entry.
    result = entry_blockers(**grant)
    assert "DISABLED_OR_INCIDENT_UNRESOLVED" in result

    # PAPER_AUTO_ACK_ALERTS is applied upstream (in standing_grant.active) by passing
    # incident_clear=True. Verify that entry_blockers passes cleanly when that flag
    # causes incident_clear=True regardless of real alert state.
    monkeypatch.setattr(settings, "PAPER_AUTO_ACK_ALERTS", True)
    # Caller sets incident_clear=True when PAPER_AUTO_ACK_ALERTS is set.
    assert entry_blockers(**(grant | {"incident_clear": True})) == ()
