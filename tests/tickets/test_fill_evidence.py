from decimal import Decimal
from types import SimpleNamespace

from app.services.fill_evidence import observed_fills, stop_coverage


def test_partial_executions_tie_out_and_duplicate_activity_does_not_inflate_units():
    order = dict(id="order", symbol="EX", side="buy", filled_qty="12")
    a = dict(
        order_id="order",
        symbol="EX",
        side="buy",
        id="first",
        qty="8",
        price="9",
        activity_type="FILL",
        transaction_time="2026-01-05T15:00:00Z",
    )
    b = a | dict(id="second", qty="4", price="12")
    q, p, refs, err = observed_fills(order, [b, a, a])
    assert q == "12" and Decimal(p) == 10 and refs == ["first", "second"] and err is None
    for data in ([], [a], [a, a | {"qty": "12"}], [a, b | {"side": "sell"}]):
        q, p, refs, err = observed_fills(order, data)
        assert q is None and p is None and not refs and err


def test_stop_shortfall_requires_native_link_and_matching_position():
    ticket = SimpleNamespace(instrument_id="asset", stop_tif="GTC", stop_price=Decimal("9"))
    child = dict(
        id="stop",
        asset_id="asset",
        side="sell",
        type="stop",
        status="new",
        time_in_force="gtc",
        extended_hours=False,
        filled_qty="0",
        stop_price="9",
        qty="8",
    )
    p = dict(id="parent", order_class="oto", legs=[child])
    position = [dict(asset_id="asset", qty="12", side="long")]
    assert stop_coverage(p, position, ticket, "12")[0] == "PARTIAL"
    for parent, holdings in [
        (p, []),
        (p | {"legs": []}, position),
        (p | {"legs": [child | {"qty": "12"}]}, position),
        (p | {"legs": [child | {"status": "held"}]}, position),
    ]:
        assert stop_coverage(parent, holdings, ticket, "12")[0] == "UNCONFIRMED"
