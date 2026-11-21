from datetime import UTC, datetime, timedelta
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
