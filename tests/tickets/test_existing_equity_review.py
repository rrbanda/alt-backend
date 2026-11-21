from datetime import UTC, datetime
from decimal import Decimal as D
from uuid import uuid4

from app.services.momentum_risk import external_oco_stops, position_marks
from scripts.existing_equity_review import reconstruct


def test_posting_time_and_missing_marks_are_not_invented():
    at = datetime(2026, 11, 2, 15, tzinfo=UTC)
    rows = [
        dict(activity_type="CSD", date="2026-11-02", net_amount="100"),
        dict(
            activity_type="FILL",
            transaction_time=at.isoformat(),
            side="buy",
            symbol="EX",
            qty="1",
            price="40",
        ),
    ]
    assert reconstruct(at, rows, {("EX", int(at.timestamp())): D(50)})["equityBounds"] is None
    assert reconstruct(at, rows, {("EX", int(at.timestamp()) - 60): D(41)})["equityBounds"] == [
        1,
        101,
    ]


async def test_external_oco_requires_both_independently_observed_working_legs():
    now = datetime.now(UTC)
    common = dict(
        asset_id="asset",
        symbol="EX",
        side="sell",
        qty="2",
        filled_qty="0",
        status="new",
        time_in_force="gtc",
        extended_hours=False,
    )
    stop = common | dict(id=str(uuid4()), type="stop", stop_price="95", limit_price=None)
    tp = common | dict(
        id=str(uuid4()), type="limit", limit_price="115", legs=[stop], order_class="oco"
    )
    flat = [tp, stop]

    async def read(path, *args, **kw):
        return flat if path == "/orders" else tp

    obs = dict(
        start=now,
        end=now,
        account=dict(cash="300", equity="500"),
        orders=[tp],
        positions=[
            dict(
                asset_id="asset",
                symbol="EX",
                qty="2",
                side="long",
                current_price="100",
                avg_entry_price="102",
                market_value="200",
            )
        ],
    )
    for expected in (D(14), D(200)):
        verified = await external_oco_stops(obs, {}, read)
        lines, _, risk = position_marks(obs, {"EX": D(2)}, {}, now, external_stops=verified)
        assert risk == expected
        assert lines[0]["unrealizedPnlUsd"] == "-4"
        assert lines[0]["markToStopDownsideUsd"] == ("10" if expected == 14 else None)
        assert lines[0]["entryToStopPnlUsd"] == ("-14" if expected == 14 else None)
        assert lines[0]["riskBasis"] == (
            "MAX_MARK_OR_COST_TO_VERIFIED_STOP" if expected == 14 else "FULL_MARKET_VALUE"
        )
        assert lines[0]["stopOrderId"] == (stop["id"] if expected == 14 else None)
        flat.pop()
