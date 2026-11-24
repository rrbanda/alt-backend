import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from sqlalchemy import text

from app.models.ticket import EnrolledSigner
from app.research.decisions import digest
from app.services import auto_ranked_pilot as pilot
from app.services import standing_grant as grant

NOW = datetime(2026, 11, 24, 15, tzinfo=UTC)


def test_recurring_paper_terms_do_not_change_prior_grants():
    args = ("paper:local-strategy-shadow", "desk", "fixture", NOW)
    old = grant.policy(*args, admin=True, swing=True, free=True)
    p = grant.policy(*args, admin=True, swing=True, free=True, ranked_pilot=True)
    assert p["expires"] is None and p["automation"] == pilot.VERSION
    assert p["generation"] == 1 and p["procedureScope"] == "swing"
    assert not {"mechanical", "mechanicalGate", "mechanicalReferenceException"} & p.keys()
    assert old["generation"] == 0 and old["mechanicalGate"] == "PROTECTED_TO_RECONCILED_FLAT_GROSS"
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
        {"symbol": "AMZN"},
        {"symbol": "AAPL"},
    ],
)
def test_final_handoff_caps(delta):
    p = dict(
        symbol="FIXTURE", units=1, limit="200", stop="190.10", target="220", feeBoundUsd="0.10"
    )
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


async def test_policy_owner_signature_covers_caps_and_account(db):
    key = Ed25519PrivateKey.generate()
    args = ("paper:local-strategy-shadow", "desk", "native", NOW)
    p = grant.policy(*args, admin=True, free=True, swing=True, ranked_pilot=True) | {
        "owner": "fixture"
    }
    db.add(
        EnrolledSigner(
            key_id="fixture",
            scope=args[0],
            actor="fixture",
            public_key_hex=key.public_key().public_bytes_raw().hex(),
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    await db.flush()
    with pytest.raises(ValueError, match="SIGNED"):
        await grant.signed_pilot(db, p)
    signed = p | {
        "ownerSignature": {"keyId": "fixture", "signature": key.sign(rfc8785.dumps(p)).hex()}
    }
    await grant.signed_pilot(db, signed)
    for change in ({"pilotLimits": dict(slots=2)}, {"account": "other"}, {"generation": 0}):
        with pytest.raises(HTTPException):
            await grant.signed_pilot(db, signed | change)


@pytest.fixture
def smoke():
    def c():
        return str(uuid4())

    asset = c()
    approval = dict(
        symbol="SPY",
        asset=asset,
        original="fixture",
        cash="1000",
        limit="100",
        stop="99",
        target="101",
        quoteAt=NOW.isoformat(),
    )
    entry = dict(client="spy-" + digest(approval)[:40], terms={})
    order = dict(
        asset_id=asset,
        symbol="SPY",
        qty="1",
        time_in_force="gtc",
        extended_hours=False,
        side="sell",
    )
    kids = [
        order | dict(id=c(), type="stop", status="canceled", filled_qty="0", stop_price="99"),
        order | dict(id=c(), type="limit", status="filled", filled_qty="1", limit_price="101"),
    ]
    parent = order | dict(
        id=c(),
        type="limit",
        side="buy",
        status="filled",
        filled_qty="1",
        limit_price="100",
        order_class="bracket",
        client_order_id=entry["client"],
        legs=kids,
    )
    fills = [
        dict(
            id=c(),
            symbol="SPY",
            activity_type="FILL",
            side=r["side"],
            order_id=r["id"],
            qty="1",
            price=r["limit_price"],
            transaction_time=NOW.isoformat(),
        )
        for r in (parent, kids[1])
    ]
    hashes = {
        f["id"]: digest([f[k] for k in ("order_id", "qty", "price", "transaction_time")])
        for f in fills
    }
    protected = dict(
        state="PROTECTED",
        bought="1",
        owned="1",
        parent=parent["id"],
        checkedChildren=sorted(k["id"] for k in kids),
        legs=[[k["id"], k["type"], "new"] for k in kids],
        executions=dict([next(iter(hashes.items()))]),
    )
    flat = protected | dict(
        state="FLAT",
        owned="0",
        brokerStatus="filled",
        gross="1",
        bookedCash="1001",
        cashTied=True,
        legs=[[k["id"], k["type"], k["status"]] for k in kids],
        executions=hashes,
    )
    row = (digest(approval), approval, entry, protected, flat)
    snap = dict(
        native="bound",
        reconciled=True,
        start=NOW,
        at=NOW,
        orders=[],
        openOrderIds=[],
        positions=[],
        activities=fills,
        pilotTerminalRef=pilot.receipt(row),
    )
    return row, parent, deepcopy(kids), snap


def test_spy_terminal_requires_same_independent_legs_and_cash(smoke):
    row, parent, direct, snap = smoke
    pilot.spy_chain(*row)
    pilot.verify_native(row, parent, direct)
    pilot.check_book(snap, "bound", NOW, row)
    for delta in (
        dict(checkedChildren=[]),
        dict(parent=str(uuid4())),
        dict(state="PROTECTED"),
        dict(executions=row[3]["executions"]),
        dict(cashTied=False),
        dict(bookedCash="1002"),
    ):
        with pytest.raises(ValueError):
            pilot.spy_chain(*row[:-1], row[-1] | delta)
    for delta in (
        dict(status="new"),
        dict(stop_price="98"),
        dict(parent_order_id=str(uuid4())),
        dict(replaced_by=str(uuid4())),
    ):
        with pytest.raises(ValueError):
            pilot.verify_native(row, parent, [direct[0] | delta, direct[1]])
    for delta in (
        dict(start=NOW - timedelta(seconds=6)),
        dict(native="other"),
        dict(orders=[{}]),
        dict(reconciled=False),
        dict(positions=[dict(symbol="AAPL", qty="1", side="long")]),
        dict(activities=snap["activities"][:1]),
    ):
        with pytest.raises(ValueError):
            pilot.check_book(snap | delta, "bound", NOW, row)


async def test_unknown_original_prevents_admission_even_if_spy_flat(smoke, monkeypatch):
    from unittest.mock import AsyncMock

    row, _, _, snap = smoke
    monkeypatch.setattr(pilot, "terminal", AsyncMock(return_value=row))
    db = AsyncMock()
    db.scalar.return_value = False
    with pytest.raises(ValueError, match="AAPL_UNKNOWN_RESERVES_POSITION_SLOT"):
        await pilot.admission(db, "scope", "desk", "bound", NOW, pilot.CAPS, snap=snap)
    db.execute.assert_not_awaited()


async def test_scoped_latest_terminal_and_missing_original_on_migrated_db(db, smoke):
    _, approval, entry, protected, flat = smoke[0]
    approval = approval | dict(
        scope="fixture",
        native="bound",
        desk="desk",
        incident="HALT_AND_ALERT",
        expires=(datetime.now(UTC) + timedelta(days=7)).isoformat(),
    )
    ref = digest(approval)
    entry = entry | {"client": "spy-" + ref[:40]}
    await db.execute(
        text("""insert into accounts(id,scope,type,name,sync_status)
                            values('desk','fixture','TAXABLE','fixture','SYNCED')""")
    )
    await db.execute(
        text("""insert into standing_sleeves values ('fixture','desk','bound','{}')""")
    )
    await db.execute(
        text("""insert into spy_smoke_approval(native,ref,body,issuer)
                        values('bound',:r,cast(:p as jsonb),'alt_paper_control')"""),
        dict(r=ref, p=json.dumps(approval)),
    )

    async def observation(key, body, offset):
        await db.execute(
            text("""insert into spy_smoke_events(ref,event,body,at)
            values(:r,:k,cast(:b as jsonb),:t)"""),
            dict(r=ref, k=key, b=json.dumps(body), t=NOW + timedelta(seconds=offset)),
        )

    await observation("ENTRY", entry, 0)
    await observation("READ:" + digest(protected), protected, 1)
    await observation("READ:" + digest(flat), flat, 2)
    row = await pilot.terminal(db, "fixture", "desk", "bound")
    snap = smoke[-1] | {"pilotTerminalRef": pilot.receipt(row)}
    with pytest.raises(ValueError, match="AAPL_UNKNOWN"):
        await pilot.admission(db, "fixture", "desk", "bound", NOW, pilot.CAPS, snap=snap)
    with pytest.raises(ValueError, match="SPY_TERMINAL"):
        await pilot.terminal(db, "fixture", "wrong-desk", "bound")
    await observation("READ:latest", flat | dict(state="UNKNOWN"), 3)
    with pytest.raises(ValueError, match="SPY_TERMINAL"):
        await pilot.terminal(db, "fixture", "desk", "bound")
