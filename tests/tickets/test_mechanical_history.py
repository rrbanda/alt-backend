import json
from copy import deepcopy
from decimal import Decimal as D
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.research.decisions import digest
from app.services.mechanical_history import aggregate
from app.services.mechanical_replay import check_capacity, pin_proposal, replay
from tests.tickets.test_one_recovery_oco import sample_case


def case():
    t, p, book, _, _, _, now = sample_case()
    terms = t["terms"] | {"scope": "paper:local-strategy-shadow"}
    old = digest(terms)
    proposal = terms | dict(original=old)
    new = digest(proposal)
    trial = {
        old: terms | dict(client="pv-" + old[:40]),
        new: proposal | dict(client="pv2-" + new[:40]),
    }
    parents = {}
    activities = []
    for i in trial:
        parent = deepcopy(p)
        parent["client_order_id"] = trial[i]["client"]
        for r in [parent, *parent["legs"]]:
            r["id"] = str(uuid4())
        parents[i] = parent
        activities.append(book["activities"][0] | dict(id=i, order_id=parent["id"]))
    orders = [r for p in parents.values() for r in p["legs"]]
    book.update(
        reconciled=True,
        at=now,
        orders=orders,
        openOrderIds=[r["id"] for r in orders],
        activities=activities,
        positions=[book["positions"][0] | dict(symbol="AAPL", side="long", qty="2")],
    )
    return trial, parents, book, now


def test_two_brackets_and_duplicate_delivery_are_ticket_sized():
    ts, ps, s, at = case()
    s["activities"].append(s["activities"][0].copy())
    old, new = ts
    res = aggregate(ts, ps, s, at, unknown_sells={new})
    assert {x["owned"] for x in res["lots"].values()} == {"1"}
    assert res["lots"][old]["covered"] == "1" and res["lots"][new]["covered"] == "0"
    assert res["lots"][old]["sellHold"] == "1"
    assert res["lots"][new]["sellHold"] == "2"
    assert set(res["executions"]) == set(ts)
    assert "UNKNOWN_SELL" in res["blockers"]


def test_two_native_brackets_exit_independently_from_reloaded_broker_evidence():
    ts, ps, snap, at = case()
    old, new = ts
    book = aggregate(ts, ps, snap, at)
    assert all(lot["covered"] == "1" for lot in book["lots"].values())
    for index, (ticket, price, kind) in enumerate(
        ((old, "349.42", "limit"), (new, "339.10", "stop"))
    ):
        # Reconstruct the independent complete observation after each native
        # execution, without copying any prior result or process-local cache.
        parent = ps[ticket]
        winner, sibling = sorted(parent["legs"], key=lambda leg: leg["type"] != kind)
        winner.update(status="filled", filled_qty="1")
        sibling["status"] = "canceled"
        snap["activities"].append(
            dict(
                snap["activities"][index],
                order_id=winner["id"],
                id=str(uuid4()),
                side="sell",
                price=price,
            )
        )
        snap["orders"] = [r for r in snap["orders"] if r["id"] not in {winner["id"], sibling["id"]}]
        snap["openOrderIds"] = [r["id"] for r in snap["orders"]]
        if index == 0:
            snap["positions"][0]["qty"] = "1"
        else:
            snap["positions"] = []
        book = aggregate(deepcopy(ts), deepcopy(ps), deepcopy(snap), at)
        assert book["lots"][ticket]["terminalFlat"]
        assert book["lots"][ticket]["sellHold"] == "0"
        if index == 0:
            assert book["lots"][new]["covered"] == book["lots"][new]["owned"] == "1"
            assert book["lots"][new]["realizedGrossUsd"] is None
    assert [book["lots"][k]["realizedGrossUsd"] for k in (old, new)] == ["6.92", "-3.40"]
    assert sum(D(lot["fillCashFlowUsd"]) for lot in book["lots"].values()) == D("3.52")
    assert not aggregate(ts, ps, snap, at, unknown_sells={new})["lots"][new]["terminalFlat"]


@pytest.mark.parametrize(
    "mutation,reason",
    [
        ("exec", "TRIAL_FILL_CONFLICT"),
        ("parent", "TRIAL_PARENT_CHANGED"),
        ("swap", "TRIAL_NATIVE_ID_REUSED"),
        ("inventory", "AGGREGATE_INVENTORY_MISMATCH"),
        ("foreign", "FOREIGN_EXECUTION"),
        ("open", "FOREIGN_OPEN_ORDER"),
    ],
)
def test_attribution_conflicts(mutation, reason):
    ts, ps, s, at = case()
    old, new = ts
    if mutation == "exec":
        s["activities"][1]["id"] = s["activities"][0]["id"]
    elif mutation == "parent":
        ps[new]["client_order_id"] = ts[old]["client"]
    elif mutation == "swap":
        ps[new]["legs"][0] = ps[old]["legs"][0]
    elif mutation == "inventory":
        s["positions"][0]["qty"] = "1"
    elif mutation == "foreign":
        s["activities"] += [s["activities"][0] | dict(id="foreign", order_id=str(uuid4()))]
    else:
        oid = str(uuid4())
        s["orders"].append(s["orders"][0] | dict(id=oid))
        s["openOrderIds"].append(oid)
    with pytest.raises(ValueError, match=reason):
        aggregate(ts, ps, s, at)


def test_partial_cancel_does_not_release_late_buy_or_count_held_stop():
    ts, ps, s, at = case()
    old, new = ts
    ps[old].update(status="canceled", filled_qty="0.25")
    ps[old]["legs"][1]["status"] = "held"
    s["activities"][0]["qty"] = "0.25"
    s["positions"][0]["qty"] = "1.25"
    res = aggregate(ts, ps, s, at)
    x = res["lots"][old]
    assert (x["buyHold"], x["covered"], x["owned"]) == ("0.75", "0", "0.25")
    assert D(x["cashHold"]) == D("257.02")
    assert D(x["riskHold"]) == D("3.53")
    assert res["lots"][new]["covered"] == "1" and "PROTECTION_GAP" in res["blockers"]


async def test_migrated_unknown_pair_replay_latches_across_sessions(db, db2):
    ts, ps, s, at = case()
    old, new = ts
    terms, proposal = [{k: v for k, v in t.items() if k != "client"} for t in ts.values()]
    native = s["native"]
    args = dict(n=native, s=terms["scope"], i=old, client=ts[old]["client"], t=json.dumps(terms))
    policy = dict(
        advancePolicy="DATED_MECHANICAL_PREFLIGHT_V1",
        session="2026-11-24",
        strategyEnabled=False,
        procedureScope="mechanical",
        mode="PAPER",
        entryTiming="ALT_MOM_PAPER_RTH_0930_V1",
        issuerChannel="LOCAL_PODMAN_ADMIN",
        brokerEndpoint="https://paper-api.alpaca.markets",
    )

    def schema(connection, fn, rev):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = connection
        fn(cfg, rev)

    cx = await db.connection()
    await cx.run_sync(schema, command.downgrade, "0052_entry_diagnostics")
    for query in (
        """insert into accounts(id,scope,type,name,sync_status)
           values('desk',:s,'TAXABLE','fixture','SYNCED')""",
        "insert into standing_sleeves values(:s,'desk',:n,'{}')",
        """insert into standing_grants values('activation',:s,'desk',:n,0,
            '2026-11-23','2026-11-24 14:31:00+00',cast(:p as jsonb),null,
            'DATED_MECHANICAL_PREFLIGHT_V1')""",
        """insert into paper_validation_gates values
           (:s,'desk',:n,1,now(),'activation','{}','PAPER_TEST_PAUSED')""",
        """insert into paper_validation_tickets(id,scope,desk,activation,generation,terms,
           expires,client_id) values
           (:i,:s,'desk','activation',1,cast(:t as jsonb),now(),:client)""",
        "insert into standing_probes values(:n,'activation',:i)",
    ):
        await db.execute(text(query), args | dict(p=json.dumps(policy)))
    await cx.run_sync(schema, command.upgrade, "head")
    assert not await db.scalar(text("select count(*) from mechanical_pairs_v2"))
    assert await pin_proposal(db, proposal) == new
    await db.commit()
    with pytest.raises(DBAPIError):
        await pin_proposal(db2, proposal | dict(other="second successor"))
    await db2.rollback()
    flat = s | dict(positions=[], orders=[], activities=[], openOrderIds=[])
    clean = await replay(db2, native, dict.fromkeys(ts), flat, at)
    assert not clean["latched"] and not clean["eligible"]
    assert sum(D(v["cashHold"]) for v in clean["receipt"]["lots"].values()) == D("685.32")
    await db2.commit()
    filled = await replay(db, native, ps, s, at, unknown_sells={new})
    assert filled["latched"] and not filled["eligible"]
    await db.commit()
    missing = await replay(db2, native, dict.fromkeys(ts), flat, at)
    assert (
        missing["latched"] and missing["receipt"]["executions"] == filled["receipt"]["executions"]
    )
    assert missing["receipt"]["unknownSells"] == [new]
    assert missing["receipt"]["blockers"] == [
        "TRIAL_HISTORY_REGRESSED",
        "ORIGINAL_PROTECTION_UNVERIFIED",
    ]
    assert (
        await db2.scalar(
            text("""select count(*) from alerts where severity='CRITICAL'
        and alert_type='ORIGINAL_PROTECTION_UNVERIFIED'""")
        )
        == 1
    )
    assert await db2.scalar(text("select count(*) from paper_validation_tickets")) == 1
    assert (
        await db2.scalar(text("select pinned_disposition from mechanical_pairs_v2"))
        == "UNKNOWN_IN_FLIGHT"
    )
    with pytest.raises(DBAPIError):
        await db2.execute(text("delete from mechanical_pairs_v2"))


def test_original_cash_heat_and_slot_reserved_before_existing_preflight():
    ts, _, s, at = case()
    old, new = ts
    result = aggregate(
        ts, dict.fromkeys(ts), s | dict(activities=[], positions=[], orders=[], openOrderIds=[]), at
    )
    book = dict(
        native=s["native"],
        isOpen=True,
        reconciled=True,
        protected=True,
        streamHealthy=True,
        lossPaused=False,
        at=at,
        quoteAt=at,
        occupiedAssets=[],
        slots=0,
        bid="342.40",
        ask="342.50",
        sleeveEquity="25000",
        sectorUsed="0",
        openAndReservedRisk="0",
        freeAccountCash="685.32",
        freeSleeveCash="25000",
    )

    def check(**changes):
        check_capacity(result["lots"][old], ts[new]["order"], book | changes, s["native"], at)

    check()
    for changes in (
        dict(freeAccountCash="685.31"),
        dict(openAndReservedRisk="494"),
        dict(slots=4),
        dict(ask="343.00"),
    ):
        with pytest.raises(ValueError):
            check(**changes)
