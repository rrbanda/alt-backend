from datetime import datetime, timedelta
from decimal import Decimal as D
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.auth import User
from app.config import settings
from app.research.decisions import digest
from app.services import standing_grant as g
from app.services import standing_probe as probe
from app.services import validation_exit_recovery as exits
from tests.tickets.test_one_recovery_oco import sample_case
from tests.tickets.standing_fixture import original  # noqa: F401


async def test_one_owner_consent_expiry_disable_and_renewal(original, engine, monkeypatch):
    f, _, m, n, at = original

    def migrate(cx):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        command.upgrade(cfg, "head")

    async with engine.begin() as cx:
        await cx.run_sync(migrate)
    monkeypatch.setattr(settings, "MOMENTUM_PAPER_AUTO", False)
    monkeypatch.setattr(settings, "MOMENTUM_STANDING_PAPER", True)
    s = settings.gate_scope
    d = m["desk"]
    u = User(settings.OWNER_SUBJECT, None, s)
    snap = dict(
        native=n,
        at=at,
        reconciled=True,
        availableCash="40000",
        bookedCash="40000",
        accountEquity="60000",
        externalAssets=["amzn"],
        openOrderIds=[],
    )

    def body(t):
        return g.policy(s, d, n, t, swing=True)

    b = body(at)
    ref = digest(b)
    async with f.begin() as db:
        await g.enable(db, u, b, ref, snap=snap, now=at)
        baseline = await db.scalar(text("select baseline from standing_sleeves"))
        assert (await g.active(db, s, d, n, at))["policy"]["allowMarketFallback"] is False
        with pytest.raises(ValueError, match="MECHANICAL_PROTECTION"):
            await g.require_validation(db, s, d, n)
        with pytest.raises(ValueError, match="OUTSIDE_GRANT"):
            await g.active(db, s, d, n, at + timedelta(days=7))
        with pytest.raises(ValueError, match="ORIGINATING"):
            await g.active(db, s, d, n, at, for_entry=False)
        await g.disable(db, u, d, n, ref, at)
        with pytest.raises(ValueError, match="DISABLED"):
            await g.active(db, s, d, n, at)
        assert (await g.active(db, s, d, n, at + timedelta(days=8), for_entry=False, grant_id=ref))[
            "id"
        ] == ref
        later = at + timedelta(minutes=10)
        b2 = body(later)
        await g.enable(db, u, b2, digest(b2), snap=snap | {"at": later}, now=later)
        assert await db.scalar(text("select baseline from standing_sleeves")) == baseline
        await db.execute(text("update trading_gates set gate_status='FROZEN' where id=1"))
        with pytest.raises(ValueError, match="GATE_OR_ACCOUNT"):
            await g.active(db, s, d, n, later, for_entry=False, grant_id=ref)


@pytest.mark.parametrize("fallback", [False, True])
def test_ioc_uses_fresh_bid_and_fallback_is_exclusive(fallback):
    t, o, s, c, q, tr, now = sample_case()
    b = t["terms"]["order"]
    b.update(standingPricing="ATR14_2R", tick=".01")
    b["timeExit"].update(minPrice=".01", allowMarketFallback=fallback)
    t["id"] = digest(t["terms"])
    t["client_id"] = o["client_order_id"] = "pv-" + t["id"][:40]
    legs = [k["id"] for k in o["legs"]]
    claims = {"CANCEL_PAIR": exits.action(t["id"], "CANCEL_PAIR", legs)}
    for k in o["legs"]:
        k.update(status="canceled")
    s["orders"] = []
    _, cmd = exits.classify(t, o, s, claims, {}, c, q, tr, now)
    assert cmd["kind"] == "IOC" and cmd["floor"] == "341.49"
    claims["IOC"] = cmd
    ioc = o["legs"][0] | dict(
        id=str(uuid4()),
        client_order_id=cmd["client"],
        order_class="simple",
        status="expired",
        time_in_force="ioc",
        limit_price=cmd["floor"],
    )
    _, residual = exits.classify(t, o, s, claims, {"IOC": ioc}, c, q, tr, now)
    assert residual["kind"] == ("MARKET" if fallback else "RECOVERY_OCO")
    ioc["status"] = "pending_cancel"
    s["orders"] = [ioc]
    assert exits.classify(t, o, s, claims, {"IOC": ioc}, c, q, tr, now)[1] is None


@pytest.mark.parametrize("minute", [30, 45])
async def test_compiled_prices_use_only_prior_completed_bars(minute):
    from app.research import alt_mom as m

    now = datetime.fromisoformat("2026-11-23T09:45:02-05:00")
    now = now.replace(minute=minute)
    from app.research import entry_timing as timing

    policy = {"entryTiming": timing.OPEN} if minute == 30 else {}
    cal = m.schedule(now.date() - timedelta(days=430), now.date())
    days = sorted(d for d in cal if d < now.date())[-252:]
    rows = [dict(t=cal[d].isoformat(), o="100", c="100", h="101", l="99", v=10000) for d in days]
    a = str(uuid4())

    async def read(path, *_, **kw):
        return {
            "/assets/AAPL": dict(
                symbol="AAPL", id=a, status="active", tradable=True, **{"class": "us_equity"}
            ),
            "/corporate-actions": {"corporate_actions": {}},
            "/stocks/AAPL/bars": dict(bars=rows, symbol="AAPL"),
            "/clock": dict(timestamp=now.isoformat(), is_open=True),
            "/stocks/AAPL/quotes/latest": dict(
                symbol="AAPL",
                quote=dict(
                    t=now.isoformat(),
                    bp="100.01",
                    ap="100.02",
                    bs=1,
                    **{"as": 1},
                    ax="V",
                    bx="V",
                    c=["R"],
                ),
            ),
        }[path]

    async def resolver(native, asset, symbol, at):
        from tests.tickets.fee_fixture import fixture_card

        assert native == "fixture" and asset == a and symbol == "AAPL"
        return dict(
            tickUsd=".01",
            **fixture_card("0.50"),
            validUntil=(at + timedelta(seconds=20)).isoformat(),
        )

    result = await probe.order_at(
        now, False, read=read, native="fixture", resolver=resolver, policy=policy
    )
    assert result["feeBound"] == "0.50"
    assert tuple(D(result[k]) for k in ("limit", "stop", "target")) == (
        D("100.50"),
        D("96.50"),
        D("108.50"),
    )
    rows.pop()
    with pytest.raises(ValueError, match="BAR_COVERAGE"):
        await probe.order_at(
            now, False, read=read, native="fixture", resolver=resolver, policy=policy
        )
