from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.services.funding_evidence import Movement, account_blockers, cash_tieout


def test_cash_tieout_reserves_unsettled_debits_and_waits_for_sale_settlement():
    now = datetime(2026, 1, 6, 15, tzinfo=UTC)
    inputs = dict(
        account="a",
        baseline_at=now - timedelta(days=1),
        observed_at=now,
        opening=D("100"),
        observed_cash=D("110"),
        baseline_ref="anchor",
        coverage_ref="all",
        all_movements_reconciled=True,
        no_opening_unsettled=True,
    )
    sale = Movement("a", "sale", now, now + timedelta(days=1), D("30"))
    buy = Movement("a", "buy", now, None, D("-20"))
    assert cash_tieout(**inputs, movements=[sale, sale, buy]) == 80
    assert cash_tieout(**(inputs | dict(observed_at=sale.settled)), movements=[sale, buy]) == 110
    for changes, entries in [
        ({"all_movements_reconciled": False}, [sale, buy]),
        ({"no_opening_unsettled": False}, [sale, buy]),
        ({}, [sale]),
        ({}, [sale, buy, Movement("a", "buy", now, None, D("-30"))]),
        ({}, [sale, Movement("b", "buy", now, None, D("-20"))]),
    ]:
        with pytest.raises(ValueError):
            cash_tieout(**(inputs | changes), movements=entries)


def test_reported_buying_power_never_substitutes_for_cash_proof():
    r = dict(
        cash="500",
        equity="500",
        buying_power="2000",
        settled_cash="500",
        status="ACTIVE",
        trading_blocked=False,
        account_blocked=False,
        trade_suspended_by_user=False,
    )
    assert "SETTLED_CASH_UNCONFIRMED" in account_blockers(r)
    assert "ACCOUNT_PERMISSION_UNCONFIRMED" in account_blockers(r | dict(trading_blocked=True))
