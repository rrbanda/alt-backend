"""AR-002: the reference strategy has no take-profit and requires independent lifetimes."""

from app.brokers.alpaca_order_terms import profile_vetoes
from app.brokers.alpaca_order_terms import OrderTerms, vetoes
from decimal import Decimal as D
import pytest


def test_unqualified_partial_fill_protection_blocks_gateway():
    assert set(profile_vetoes()) >= {
        "PARTIAL_FILL_PROTECTION_UNQUALIFIED",
        "ALPACA_OTO_INDEPENDENT_TIF_UNSUPPORTED",
    }


@pytest.mark.parametrize(
    "units,limit,stop,reason",
    [
        ("0", "100", "90", "WHOLE_LONG_UNITS_REQUIRED"),
        ("1.5", "100", "90", "WHOLE_LONG_UNITS_REQUIRED"),
        ("1", "90", "100", "INVALID_LIMIT_STOP_TERMS"),
        ("1", "100", "-1", "INVALID_LIMIT_STOP_TERMS"),
    ],
)
def test_invalid_order_terms_rejected(units, limit, stop, reason):
    assert reason in vetoes(OrderTerms("DAY", "GTC", D(units), D(limit), D(stop)))
