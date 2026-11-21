"""AR-002: detect changes to the published SDK order shape before reconsidering E04."""

from alpaca.trading.requests import LimitOrderRequest, StopLossRequest
from fastapi.testclient import TestClient

from app.main import create_app


def test_independent_child_lifetime_is_lost_in_serialization():
    child = StopLossRequest(stop_price=90, time_in_force="gtc")
    order = LimitOrderRequest(
        symbol="EX",
        qty=1,
        side="buy",
        limit_price=100,
        time_in_force="day",
        order_class="oto",
        stop_loss=child,
    )
    wire = order.to_request_fields()
    assert wire["time_in_force"] == "day"
    assert wire["stop_loss"] == {"stop_price": 90}


def test_ui_can_distinguish_unsupported_form_from_untested_account():
    response = TestClient(create_app()).get(
        "/api/v1/capabilities", params={"provider": "ALPACA", "task": "paper_execution"}
    )
    (row,) = response.json()["items"]
    assert row["status"] == "UNSUPPORTED" and row["lastQualifiedAt"] is None
    assert "ALPACA_OTO_INDEPENDENT_TIF_UNSUPPORTED" in row["constraints"]
