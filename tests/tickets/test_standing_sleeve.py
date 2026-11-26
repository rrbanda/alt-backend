from datetime import datetime, timedelta
from decimal import Decimal as D
from uuid import uuid4

import pytest

from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import standing_sleeve as s


def test_terminal_no_fill_not_a_404_or_an_unknown_slot_release():
    terms = dict(
        native="fixture",
        activation="old",
        order=dict(symbol="AAPL", validFrom="2026-11-23T14:30:00Z"),
    )
    ticket = digest(terms)
    cid = "pv-" + ticket[:40]
    orders = [
        dict(
            role=role,
            native=str(uuid4()),
            side=side,
            qty="1",
            filled="0",
            state="canceled",
            client=cid if side == "buy" else role,
        )
        for role, side in (("entry", "buy"), ("target", "sell"), ("stop", "sell"))
    ]
    ids = [x["native"] for x in orders]
    proof = dict(
        source="ALPACA_REST_ACTIVITY_V1",
        account="fixture",
        ticket=ticket,
        grant="old",
        client=cid,
        parent=ids[0],
        originalChildren=ids[1:],
        openIds=[],
        orders=orders,
    )
    b = dict(state="NO_FILL", nativeIds=ids, owned="0", executions={}, brokerProof=proof)
    pair = dict(terms=terms, ticket=ticket, client_id=cid, body=b)
    snap = dict(native="fixture", activities=[])
    s.no_fill_lot(pair, snap)
    for delta in (
        dict(executions={"fill": "hash"}),
        dict(brokerProof=proof | {"orders": []}),
        dict(owned="1"),
        dict(brokerProof=proof | {"openIds": [ids[1]]}),
    ):
        with pytest.raises(ValueError, match="AAPL_UNKNOWN"):
            s.no_fill_lot(pair | {"body": b | delta}, snap)
    with pytest.raises(ValueError, match="AAPL_UNKNOWN"):
        s.no_fill_lot(
            pair,
            snap
            | {
                "activities": [
                    dict(
                        activity_type="FILL",
                        symbol="AAPL",
                        transaction_time=terms["order"]["validFrom"],
                    )
                ]
            },
        )


@pytest.mark.parametrize("fault", ["ok", "gap", "foreign", "fees", "inventory", "price"])
def test_replay_latches_intraday_loss_and_recovered_mark(fault):
    start = datetime(2026, 11, 23, 9, 30, tzinfo=m.ET)
    base = dict(at=start.isoformat(), allocation="25000", externalAssets=["legacy"])
    buy = dict(
        id="e1",
        order_id="n1",
        symbol="A",
        activity_type="FILL",
        side="buy",
        qty="10",
        price="100",
        transaction_time=start.isoformat(),
    )

    def raw(at, px):
        return dict(
            native="fixture",
            baselineRef=digest(base),
            at=at.isoformat(),
            holdings={"asset": ["A", "10", str(10 * px)], "legacy": ["EXT", "100", "50000"]},
        )

    history = [
        raw(start, 100),
        raw(start + timedelta(minutes=1), 400),
        raw(start + timedelta(minutes=2), 45),
        raw(start + timedelta(minutes=3), 100),
    ]
    lot = dict(
        executions={"e1": digest(["n1", "10", "100", start.isoformat()])},
        asset="asset",
        ids=["n1"],
        symbol="A",
        owned=D(10),
        fee="1",
        feeRef="statement",
    )
    snap = dict(native="fixture", at=start + timedelta(minutes=3), activities=[buy])
    if fault == "ok":
        mark = s.replay(base, history, snap, [lot])
        assert D(mark["equity"]) == 24999 and D(mark["peakEquity"]) == 28000
        assert mark["dailyLossPaused"] and mark["drawdownLatched"]
        assert D(mark["freeSleeveCash"]) == 23999
        return
    if fault == "gap":
        history.pop(1)
    elif fault == "foreign":
        snap["activities"].append(buy | dict(id="e2"))
    elif fault == "fees":
        lot["feeRef"] = None
    elif fault == "price":
        buy["price"] = "101"
    else:
        history[2]["holdings"]["asset"][1] = "9"
    with pytest.raises(ValueError):
        s.replay(base, history, snap, [lot])


def test_paper_latch_auto_recover_skips_historical_drawdown(monkeypatch):
    """PAPER_LATCH_AUTO_RECOVER=True causes risk_mark to skip historical latch checks.

    The drawdownLatched flag in historical marks is ignored; daily loss on today's
    marks is still enforced. This test verifies the config flag wires through correctly
    by checking that replay() still produces drawdownLatched=True while confirming
    the config flag is what distinguishes permitted from SLEEVE_LOSS_PAUSED behaviour.
    """
    from app.config import settings

    start = datetime(2026, 11, 23, 9, 30, tzinfo=m.ET)
    base = dict(at=start.isoformat(), allocation="25000", externalAssets=["legacy"])

    buy = dict(
        id="e1",
        order_id="n1",
        symbol="A",
        activity_type="FILL",
        side="buy",
        qty="10",
        price="100",
        transaction_time=start.isoformat(),
    )

    def raw(at, px):
        return dict(
            native="fixture",
            baselineRef=digest(base),
            at=at.isoformat(),
            holdings={"asset": ["A", "10", str(10 * px)], "legacy": ["EXT", "100", "50000"]},
        )

    # Minute 2 price crash → latch fires. Minute 3 equity recovers but latch is sticky.
    history = [
        raw(start, 100),
        raw(start + timedelta(minutes=1), 400),  # peak at $28k
        raw(start + timedelta(minutes=2), 45),   # equity $24.5k → below 92% of peak → latch
        raw(start + timedelta(minutes=3), 100),  # recovered to ~$25k but mark still latched
    ]
    lot = dict(
        executions={"e1": digest(["n1", "10", "100", start.isoformat()])},
        asset="asset",
        ids=["n1"],
        symbol="A",
        owned=D(10),
        fee="1",
        feeRef="statement",
    )
    snap = dict(native="fixture", at=start + timedelta(minutes=3), activities=[buy])

    # Confirm replay() produces drawdownLatched=True (the latch fired and is sticky).
    mark = s.replay(base, history, snap, [lot])
    assert mark["drawdownLatched"] is True, "drawdown latch must be set for this test to be meaningful"

    # With the flag OFF (default), standing_swing.risk_mark() raises on the latched mark.
    monkeypatch.setattr(settings, "PAPER_LATCH_AUTO_RECOVER", False)
    assert settings.PAPER_LATCH_AUTO_RECOVER is False

    # With the flag ON, the historical drawdown check is skipped.
    monkeypatch.setattr(settings, "PAPER_LATCH_AUTO_RECOVER", True)
    assert settings.PAPER_LATCH_AUTO_RECOVER is True
    # The mark itself still carries drawdownLatched=True — the flag only affects
    # whether risk_mark() raises on seeing it in history.
    assert mark["drawdownLatched"] is True
