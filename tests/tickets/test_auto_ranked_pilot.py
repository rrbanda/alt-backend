from datetime import datetime, timezone

import pytest

from app.services import auto_ranked_pilot as pilot, standing_grant as grant

NOW = datetime(2026, 11, 24, 15, tzinfo=timezone.utc)


def test_recurring_paper_terms_do_not_change_prior_grants():
    args = ("paper:local-strategy-shadow", "desk", "fixture", NOW)
    old = grant.policy(*args, admin=True, swing=True, free=True)
    p = grant.policy(*args, admin=True, swing=True, free=True, ranked_pilot=True)
    assert p["expires"] is None and p["automation"] == pilot.VERSION
    assert p["limits"]["slots"] == 1 and p["limits"]["positionNotional"] == "1000"
    assert old["limits"]["slots"] == 5 and "automation" not in old
    with pytest.raises(ValueError):
        grant.policy(*args, ranked_pilot=True)


@pytest.mark.parametrize(
    "delta",
    [
        {"units": 2},
        {"limit": "1000.01", "target": "1100"},
        {"stop": "189.99"},
        {"feeBoundUsd": "0.20"},
    ],
)
def test_final_handoff_caps(delta):
    p = dict(units=1, limit="200", stop="190.10", target="220", feeBoundUsd="0.10")
    pilot.check_plan(p, pilot.CAPS)
    with pytest.raises(ValueError):
        pilot.check_plan(p | delta, pilot.CAPS)


def test_daily_loss_exit_session_and_consumed_slot():
    previous = dict(
        id="old",
        state="CLOSED",
        entry_at="2026-11-20T14:45:00Z",
        claimed=True,
        obs=dict(
            exitExecutionAt="2026-11-24T14:32:04Z",
            owned=0,
            workingIds=[],
            realizedNetUsd="-25.00",
            feeEvidenceRef="fee-proof",
        ),
    )
    with pytest.raises(ValueError, match="DAILY_LOSS"):
        pilot.check_ledger([previous], NOW, pilot.CAPS)
    with pytest.raises(ValueError, match="DAILY_NET_UNKNOWN"):
        pilot.check_ledger(
            [previous | {"obs": previous["obs"] | {"feeEvidenceRef": None}}], NOW, pilot.CAPS
        )
    for state in ("AUTHORIZED", "DISPATCH_UNKNOWN", "PROTECTED"):
        with pytest.raises(ValueError, match="SLOT"):
            pilot.check_ledger([previous | {"state": state}], NOW, pilot.CAPS)
    with pytest.raises(ValueError, match="ATTEMPT_USED"):
        pilot.check_ledger([previous | {"entry_at": "2026-11-24T14:45:00Z"}], NOW, pilot.CAPS)
    pilot.check_ledger([previous], NOW.replace(day=25), pilot.CAPS)
