import json
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import validation_worker as worker
from app.config import settings
from app.research.alt_mom import exit_window
from app.research.decisions import digest
from app.services import validation_exit_recovery as r


def sample_case():
    start, end = exit_window(date(2026, 11, 23))
    n = str(uuid4())
    asset = str(uuid4())
    u = start.isoformat()
    order = dict(
        kind="MECHANICAL",
        symbol="AAPL",
        asset=asset,
        qty=1,
        limit="342.56",
        stop="339.13",
        target="349.42",
        feeBound="0.10",
        validFrom="2026-11-23T09:45:00-05:00",
        cancelAt="2026-11-23T10:00:00-05:00",
        exitPolicy=r.POLICY,
        timeExit=dict(
            side="sell",
            qty=1,
            extendedHours=False,
            orderType="limit",
            timeInForce="ioc",
            minPrice="339.13",
            residual="ONE_ORIGINAL_PRICE_OCO",
            protectDuringPause=True,
            recoveryUntil="2026-11-23T16:00:00-05:00",
            **{"from": u, "until": end.isoformat()},
        ),
    )
    terms = dict(
        generation=1,
        desk="desk",
        scope=settings.gate_scope,
        native=n,
        activation="activation",
        order=order,
        profile="ALT_MOM_PAPER_VALIDATION_V1",
    )
    i = digest(terms)
    cid = "pv-" + i[:40]
    t = dict(
        native=n,
        terms=terms,
        id=i,
        client_id=cid,
        generation=1,
        desk="desk",
        activation="activation",
    )
    common = dict(
        asset_id=asset,
        symbol="AAPL",
        side="sell",
        qty="1",
        filled_qty="0",
        status="new",
        time_in_force="gtc",
        extended_hours=False,
    )
    tp = common | dict(id=str(uuid4()), type="limit", limit_price="349.42")
    sl = common | dict(id=str(uuid4()), type="stop", stop_price="339.13")
    o = common | dict(
        side="buy",
        type="limit",
        limit_price="342.56",
        id=str(uuid4()),
        client_order_id=cid,
        order_class="bracket",
        status="filled",
        filled_qty="1",
        legs=[tp, sl],
    )
    fill = dict(
        id="exec1",
        symbol="AAPL",
        order_id=o["id"],
        transaction_time=u,
        activity_type="FILL",
        side="buy",
        qty="1",
        price="342.50",
    )
    snap = dict(
        native=n,
        start=start,
        bookedCash="24657.50",
        positions=[dict(asset_id=asset, qty="1")],
        orders=[tp, sl],
        activities=[fill],
    )
    clock = dict(is_open=True, timestamp=u)
    quote = dict(t=u, bp="342", ap="342.02", bs=1, **{"as": 1}, ax="V", bx="V", c=["R"])
    trade = dict(t=u, p="342", x="V")
    return t, o, snap, clock, quote, trade, start


def test_recovery_price_late_fill_and_competing_order():
    t, o, s, c, q, tr, now = sample_case()
    i = t["id"]
    legs = [k["id"] for k in o["legs"]]
    claims = {k: r.action(i, k, legs) for k in ("CANCEL_PAIR", "IOC")}
    for leg in o["legs"]:
        leg["status"] = "canceled"
    s["orders"] = []
    ioc = o["legs"][0] | dict(
        id=str(uuid4()),
        client_order_id=claims["IOC"]["client"],
        order_class="simple",
        time_in_force="ioc",
        limit_price="339.13",
        status="expired",
    )

    def observe():
        return r.classify(t, o, s, claims, {"IOC": ioc}, c, q, tr, now)

    assert observe()[1]["kind"] == "RECOVERY_OCO"
    q["bp"] = "339.12"
    assert observe()[0]["incident"] == "OCO_MARKET_INVALID" and observe()[1] is None
    q["bp"] = "342"
    s["orders"] = [ioc | dict(id=str(uuid4()))]
    with pytest.raises(ValueError, match="OWNERSHIP_CONFLICT"):
        observe()
    s.update(orders=[], positions=[])
    ioc.update(status="filled", filled_qty="1")
    s["activities"].append(
        s["activities"][0] | dict(id="exec2", side="sell", price="341", order_id=ioc["id"])
    )
    result, cmd = observe()
    assert cmd is None and result["state"] == "FLAT_FEES_PENDING" and result["grossUsd"] == "-1.50"


async def test_durable_ioc_then_lost_oco_ack_restarts_lookup_only(engine, monkeypatch):
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(r, "engine", engine)
    monkeypatch.setattr(r, "sessions", factory)
    t, o, s, c, q, tr, now = sample_case()
    # Scope validation has separate real-grant coverage; this case isolates
    # durable recovery and ambiguous ACK ordering with an attributed ticket.
    t["terms"]["authorizationMode"] = "ALT_MOM_STANDING_PAPER_V1"
    t["id"] = digest(t["terms"])
    t["client_id"] = o["client_order_id"] = "pv-" + t["id"][:40]
    from app.services import standing_probe

    async def original_grant(db, desk, native, ident, *, entry):
        assert (desk, native, ident, entry) == (t["desk"], t["native"], t["id"], False)

    monkeypatch.setattr(standing_probe, "check", original_grant)
    i = t["id"]
    n = t["native"]
    monkeypatch.setattr(settings, "MOMENTUM_VALIDATION_ACCOUNT_ID", n)
    monkeypatch.setattr(r.ws.updates, "connected", True)
    monkeypatch.setattr(r.ws.updates, "native", n)
    ctx = dict(s=settings.gate_scope, n=n, i=i, cid=t["client_id"], b=json.dumps(t["terms"]))
    async with factory.begin() as db:
        await db.execute(
            text("""insert into accounts(id,scope,type,name,sync_status)
            values('desk',:s,'TAXABLE','fixture','SYNCED')"""),
            ctx,
        )
        await db.execute(
            text("""insert into trading_gates(environment,installation_id,gate_status)
            values(:env,:installation,'FROZEN')"""),
            dict(env=settings.ENVIRONMENT, installation=settings.INSTALLATION_ID),
        )
        await db.execute(
            text("""insert into paper_validation_gates values
            (:s,'desk',:n,1,now()+interval '1 hour','activation','{}','PAPER_TEST_RUNNING')"""),
            ctx,
        )
        await db.execute(
            text("""insert into paper_validation_tickets
            (id,scope,desk,activation,generation,terms,expires,client_id) values
            (:i,:s,'desk','activation',1,cast(:b as jsonb),now(),:cid)"""),
            ctx,
        )
        await db.execute(text("insert into standing_sleeves values(:s,'desk',:n,'{}')"), ctx)
        await db.execute(
            text(
                "insert into standing_grants(id,scope,desk,native,generation,issued,expires,policy) values('activation',:s,'desk',:n,0,now(),now()+interval '168 hours','{}')"
            ),
            ctx,
        )
        await db.execute(text("insert into standing_probes values(:n,'activation',:i)"), ctx)
    seen = {}
    sent = []

    async def fetch(t, claims):
        return o, s, {k: seen[k] for k in claims if k != "CANCEL_PAIR"}, c, q, tr

    async def post(method, path, **kw):
        sent.append(method)
        if method == "DELETE":
            assert path == "/" + o["legs"][0]["id"]
            for leg in o["legs"]:
                leg["status"] = "canceled"
            s["orders"] = []
        else:
            w = kw["json"]
            if w.get("order_class") != "oco":
                seen["IOC"] = (
                    o["legs"][0] | w | dict(id=str(uuid4()), status="expired", order_class="simple")
                )
            else:
                assert w["stop_loss"] == {"stop_price": "339.13"} and w["take_profit"] == {
                    "limit_price": "349.42"
                }
                target = o["legs"][0] | w | dict(id=str(uuid4()), status="new")
                stop = o["legs"][1] | dict(id=str(uuid4()), status="new")
                target["legs"] = [stop]
                seen["RECOVERY_OCO"] = target
                s["orders"] = [target, stop]
                raise TimeoutError("lost OCO acknowledgment")

    monkeypatch.setattr(worker, "request", post)

    async def step():
        return await r.timed(t, read_sample=fetch, clock=lambda: now)

    await step()
    await step()
    with pytest.raises(TimeoutError):
        await step()
    for _ in range(2):
        result = await step()
        assert result["state"] == "PROTECTED_OPEN" and result["covered"] == "1"
    assert sent == ["DELETE", "POST", "POST"]
