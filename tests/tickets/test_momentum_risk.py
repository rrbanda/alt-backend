from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import uuid4
import pytest
from sqlalchemy import text, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from app.config import settings
from app.models.risk import RiskSnapshot
from app.services import momentum_risk as r


def test_verified_flows_adjust_daily_and_peak_and_keep_crossings_latched():
    d = "2026-11-23"
    page = dict(
        equity=["25000", "26500", "25960", "26500"],
        flows=[{"JNLC": "25000"}, {"CSD": "1500"}, {}, {}],
    )
    verified = {(d, "JNLC", 1): D(25000), (d, "CSD", 1): D(1500)}
    marks = r.loss_marks([(d, page)], verified, D("26500"))
    assert (
        marks["dailyLossPaused"]
        and not marks["drawdownLatched"]
        and marks["sessionStartEquity"] == "26500"
    )
    page["equity"][2] = "24380"
    assert r.loss_marks([(d, page)], verified, D("26500"))["drawdownLatched"]
    with pytest.raises(ValueError, match="FLOW_MISMATCH"):
        r.loss_marks([(d, page)], {}, D("26500"))
    with pytest.raises(ValueError, match="INCEPTION"):
        r.loss_marks([(d, page | dict(equity=["50000", *page["equity"][1:]]))], verified, D(25000))


@pytest.mark.parametrize(
    "case", ["over", "under", "protected", "stale", "missing", "ambiguous", "rebound"]
)
async def test_production_writer_on_disposable_ledger(engine, monkeypatch, case):
    for k, v in dict(
        ENVIRONMENT="test", INSTALLATION_ID="risk", ALPACA_EXPECTED_ACCOUNT_NUMBER="offline"
    ).items():
        monkeypatch.setattr(settings, k, v)
    session = async_sessionmaker(engine, expire_on_commit=False)
    native = str(uuid4())
    asset = str(uuid4())
    scope = settings.gate_scope
    async with session.begin() as db:
        await db.execute(
            text(
                "insert into accounts(id,scope,type,name,sync_status,broker_account_ref,method,provider) values('desk',:s,'TAXABLE','fixture','SYNCED',:n,'BROKER_READ','ALPACA')"
            ),
            dict(s=scope, n=native),
        )
    when = datetime(2026, 11, 23, 14, 45, 1, tzinfo=UTC)
    px = 20 if case in {"under", "rebound"} else 100
    account = dict(
        id=native,
        created_at="2026-11-20T13:00:00Z",
        account_number="offline",
        equity="25000",
        last_equity="25000",
        cash=str(25000 - 10 * px),
        currency="USD",
    )
    pos = dict(
        symbol="EX",
        asset_id=asset,
        side="long",
        qty="10",
        market_value=str(10 * px),
        current_price=str(px),
        avg_entry_price=str(px),
    )
    orders = (
        [
            dict(
                id="stop",
                asset_id=asset,
                symbol="EX",
                side="sell",
                status="new",
                type="stop",
                order_class="simple",
                qty="10",
                filled_qty="0",
                time_in_force="gtc",
                extended_hours=False,
                stop_price="95",
            )
        ]
        if case in {"protected", "ambiguous"}
        else []
    )
    if case == "ambiguous":
        orders[0]["status"] = "pending_cancel"

    async def observe(n):
        assert n == native
        return dict(native=n, start=when, end=when, account=account, positions=[pos], orders=orders)

    full_reads = []

    async def read(path, params=None, **kw):
        if path == "/account":
            return account
        if path == "/stocks/EX/quotes/latest":
            return dict(
                symbol="EX",
                quote=dict(
                    t=(when - timedelta(seconds=30 if case == "stale" else 0)).isoformat(),
                    ax="V",
                    bx="V",
                    c=["R"],
                    bp=str(px),
                    ap=str(px),
                    bs=1,
                    **{"as": 1},
                ),
            )
        if path == "/account/activities":
            return [
                dict(
                    id="opening",
                    activity_type="JNLC",
                    date="2026-11-20",
                    net_amount="25000",
                    currency="USD",
                    status="executed",
                ),
                dict(
                    id="buy",
                    activity_type="FILL",
                    symbol="EX",
                    order_id="buy",
                    side="buy",
                    qty="10",
                    price=str(px),
                ),
            ]
        assert path == "/account/portfolio/history"
        start, end = map(datetime.fromisoformat, [params["start"], params["end"]])
        ts = list(range(int(start.timestamp()), int(end.timestamp()) + 1, 60))
        first = start.date().day == 20
        if first:
            full_reads.append(1)
        if case == "missing" and not first:
            ts.pop(3)
        values = ["25000"] * len(ts)
        if case == "rebound" and not first and when.second == 1:
            values[1] = "22500"
        return dict(
            timeframe="1Min",
            timestamp=ts,
            equity=values,
            cashflow=dict(JNLC=["25000", *(["0"] * (len(ts) - 1))]) if first else {},
        )

    async def produce():
        return await r.capture(
            "desk",
            sessions=async_sessionmaker(engine, expire_on_commit=False),
            read=read,
            observe_account=observe,
            clock=lambda: when,
        )

    result = await produce()
    mark = result["marks"]
    assert mark["eligible"] == (case in {"under", "protected"})
    assert D(mark["openStopRisk"]) == (D("50") if case == "protected" else 10 * px)
    if case == "over":
        assert "PORTFOLIO_RISK_BUDGET_EXHAUSTED" in mark["blockers"]
    if case == "missing":
        assert "INCOMPLETE_REGULAR_MINUTES" in mark["blockers"]
    if case == "stale":
        assert "POSITION_PRICE_UNCONFIRMED" in mark["blockers"]
    if case == "ambiguous":
        assert "OUTSTANDING_COMMITMENTS_UNRECONCILED" in mark["blockers"]
    when += timedelta(seconds=1)
    result2 = await produce()
    if case == "rebound":
        assert result2["marks"]["drawdownLatched"] and result2["marks"]["dailyLossPaused"]
    assert full_reads == [1] and result2["marks"]["eligible"] == mark["eligible"]
    async with session() as db:
        assert await db.scalar(text("select count(*) from momentum_equity_days")) == 1
        assert await db.scalar(
            text("select count(*) from alerts where alert_type='EXTERNAL_UNPROTECTED'")
        ) == int(case != "protected")
        assert (
            await db.scalar(select(RiskSnapshot).order_by(RiskSnapshot.as_of_utc.desc()).limit(1))
        ).momentum_marks == result2["marks"]
