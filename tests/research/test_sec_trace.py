from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.research import sec_portfolio, sec_yoy, trial_worker
from app.research.decisions import digest
from app.research.sec_fill_trace import trace
from app.services.sec_sessions import entry_window
from app.services.timed_exit_review import session_twenty
from tests.research.test_sec_portfolio import sample


@pytest.mark.parametrize("policy", [sec_portfolio.POLICY, sec_yoy.EVENT_POLICY])
@pytest.mark.parametrize("phase", ["DEVELOPMENT", "LOCKED_HOLDOUT"])
def test_worker_rejects_holdout_before_read(monkeypatch, policy, phase):
    monkeypatch.setattr(trial_worker, "read_dataset", lambda *args: pytest.fail("holdout read"))
    job = SimpleNamespace(
        terms=dict(
            strategyVersion=sec_yoy.VERSION,
            parameterDigest=digest(policy),
            datasetDigest="unused",
            window=phase,
            registration={"phase": "LOCKED_HOLDOUT"},
        )
    )
    with pytest.raises(ValueError, match="SEC_HOLDOUT_REVIEW_REQUIRED"):
        trial_worker.report(job)


def test_two_partial_fills_have_independent_stop_latency_and_fees():
    data = sec_portfolio.Bundle.model_validate(sample())
    market = data.markets[0]
    start, close = entry_window(market.filing.filed)
    quotes = [
        sec_portfolio.Quote(
            cik=market.filing.cik,
            at=start + timedelta(seconds=t),
            bid=bid,
            ask=ask,
            askUnits=a,
            bidUnits=b,
            event="QUOTE",
        )
        for t, bid, ask, a, b in [
            (0, "100", "101", 20, 20),
            (1, "100", "101", 20, 20),
            (2, "100", "101", 3, 20),
            (3, "100", "101", 17, 20),
            (4, "94", "95", 20, 20),
            (5, "93", "94", 20, 20),
            (6, "92", "93", 20, 20),
        ]
    ]
    args = dict(
        entry_day=start.date(),
        close_at=close,
        exit_close=session_twenty(start.date()),
        funded_units=20,
        fee=D(1),
        slip=D(0),
        entry_delay=timedelta(seconds=2),
        max_tape_gap=timedelta(seconds=1),
    )
    result = trace(market, quotes, **args, stop_delay=timedelta(seconds=3))
    assert (result["entered"], result["exited"], result["stopOrders"]) == (20, 20, 2)
    assert result["gapBreachLotQuotes"] == 3
    assert D(result["netPnlUsd"]) == 3 * 93 + 17 * 92 - 20 * 101 - 3
    outage = trace(market, quotes, **args, stop_delay=None)
    assert outage["remainingOwned"] == 20 and outage["netPnlUsd"] is None
    sparse = trace(market, [*quotes[:4], quotes[-1]], **args, stop_delay=timedelta(0))
    assert sparse["state"] == "TAPE_COVERAGE_UNKNOWN" and sparse["netPnlUsd"] is None
