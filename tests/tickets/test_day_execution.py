from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from dataclasses import replace

import pytest
from app.services import day_execution as policy
from app.services.strategy_agent import make_packet
from app.research.decisions import digest


def setup():
    op = datetime(2026, 11, 27, 14, 30, tzinfo=UTC)
    close = op + timedelta(hours=3, minutes=30)
    at = op + timedelta(minutes=18)
    accepted = at + timedelta(seconds=4)
    expiry = at + timedelta(seconds=9)
    asset = "8032eff1-22e1-4ef0-820e-c09cabef073b"
    run = SimpleNamespace(
        id="run",
        baseline=dict(
            observationKind="ON_DEMAND",
            feed="iex",
            asOf=at.isoformat(),
            baselineDecisionAt=(at + timedelta(seconds=2)).isoformat(),
            universeSnapshot=dict(assetIds={"EX": asset}),
        ),
    )
    item = dict(
        symbol="EX",
        signalId="base",
        state="CONFIRMED",
        expiresAt=expiry.isoformat(),
        instrumentId=asset,
        evidence=dict(
            bid="49.98", ask="50.009", rangeLow="47.129", rangeHigh="49.55", quoteAt=at.isoformat()
        ),
    )
    p = make_packet(run.id, digest([run.id, "base"]), at, expiry, [], "fixture")
    return run, item, p, asset, accepted, (op, close)


def test_day_terms_bound_to_filing_independent_asset_packet_and_clock():
    args = setup()
    c = policy.terms(*args)
    assert (c["limitUsd"], c["stopUsd"], c["riskPerShareUsd"]) == ("50.00", "47.12", "2.88")
    h = policy.Headroom(*(D(500) for _ in range(8)), remaining_orders=1, fees=D("1"))
    assert policy.size(c, replace(h, risk=D("10")), args[4]) == dict(
        units=3, maxCostUsd="151.00", plannedRiskIncludingFeesUsd="9.64"
    )
    for k in (
        "risk",
        "heat",
        "position",
        "sector",
        "max_order",
        "remaining_budget",
        "remaining_exposure",
        "cash",
    ):
        with pytest.raises(ValueError):
            policy.size(c, replace(h, **{k: D(0)}), args[4])
    with pytest.raises(ValueError):
        policy.size(c | {"stopUsd": "49.99"}, h, args[4])
    with pytest.raises(ValueError):
        policy.size(c, h, datetime.fromisoformat(c["entryExpiresAt"]))
    for idx, v in (
        (3, "wrong"),
        (2, args[2] | {"packetDigest": "0" * 64}),
        (4, datetime.fromisoformat(c["entryExpiresAt"])),
        (5, (args[-1][0], datetime.fromisoformat(c["exitTargetAt"]))),
    ):
        changed = list(args)
        changed[idx] = v
        with pytest.raises(ValueError):
            policy.terms(*changed)


def test_lifecycle_cannot_close_against_a_working_stop_or_repeat_unknown_write():
    c = policy.terms(*setup())
    at = datetime.fromisoformat(c["exitTargetAt"])

    def step(**kw):
        return policy.lifecycle(
            **(
                dict(
                    candidate=c,
                    now=at,
                    parent="filled",
                    filled=D(3),
                    owned=D(3),
                    stops=[("our-stop", "new", D(3), D(0))],
                    open_sells=["our-stop"],
                    cancel_claims=set(),
                    parent_cancel_claimed=False,
                    closing_sell_claimed=False,
                    authority=True,
                )
                | kw
            )
        )

    assert step(parent="partially_filled") == ("CANCEL_OWN_PARENT", None)
    assert step(parent="partially_filled", parent_cancel_claimed=True) == (
        "LOOKUP_PARENT_CANCEL",
        None,
    )
    assert step() == ("CANCEL_STOP", "our-stop")
    assert step(cancel_claims={"our-stop"}) == ("LOOKUP_CANCEL", None)
    assert step(authority=False) == ("FREEZE_AUTHORITY_REQUIRED", None)
    assert step(open_sells=["foreign"])[0] == "EXIT_EXTERNAL_SELL"
    # A share filled while cancellation was in flight; only the two remaining may close.
    assert step(
        owned=D(2),
        stops=[("our-stop", "canceled", D(3), D(1))],
        open_sells=[],
        cancel_claims={"our-stop"},
    ) == ("CLOSE_VERIFIED_REMAINDER", 2)
    assert step(closing_sell_claimed=True) == ("LOOKUP_CLOSING_SELL", None)
    assert step(now=datetime.fromisoformat(c["sessionClose"])) == ("RECONCILE_SESSION_ENDED", None)


def test_day_release_requires_distinct_current_signatures_for_exact_leg(monkeypatch):
    import rfc8785
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from app.config import settings
    from app.services.day_gateway import endorsements

    now = datetime.now(UTC)
    exact = dict(leg="fixture-leg", sessionClose=(now + timedelta(hours=1)).isoformat())
    body = exact | dict(
        evidenceRef="offline:gateway-study",
        startsAt=now.isoformat(),
        expiresAt=exact["sessionClose"],
    )
    packet = dict(terms=body)
    for role, name in [
        ("owner", "STRATEGY_GRANT_PUBLIC_KEY"),
        ("reviewer", "PAPER_DAY_REVIEW_PUBLIC_KEY"),
    ]:
        key = Ed25519PrivateKey.generate()
        monkeypatch.setattr(settings, name, key.public_key().public_bytes_raw().hex())
        packet[role] = key.sign(rfc8785.dumps([role, body])).hex()
    assert endorsements(packet, exact, now) == digest(body)
    assert endorsements(packet, exact | dict(leg="other"), now) is None
    assert endorsements(packet, exact, now + timedelta(hours=1)) is None
    with pytest.raises(InvalidSignature):
        endorsements(packet | dict(owner=packet["reviewer"]), exact, now)
    monkeypatch.setattr(settings, "PAPER_DAY_REVIEW_PUBLIC_KEY", settings.STRATEGY_GRANT_PUBLIC_KEY)
    assert endorsements(packet, exact, now) is None
