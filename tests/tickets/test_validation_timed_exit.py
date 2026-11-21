from datetime import date, timedelta

from app.research.alt_mom import exit_window
from app.services.validation_timed_exit import POLICY, next_action


def test_target_or_stop_wins_during_cancellation_no_competing_sell():
    start, end = exit_window(date(2026, 11, 23))
    order = dict(
        validFrom="2026-11-23T09:45:00-05:00",
        limit="342.56",
        exitPolicy=POLICY,
        timeExit={
            "from": start.isoformat(),
            "until": end.isoformat(),
            "side": "sell",
            "qty": 1,
            "extendedHours": False,
            "orderType": "limit",
            "timeInForce": "ioc",
            "minPrice": "339.13",
        },
    )
    kids = [
        dict(type="limit", id="tp", status="new", filled_qty="0"),
        dict(type="stop", id="sl", status="new", filled_qty="0"),
    ]
    parent = dict(status="filled", filled_qty="1", legs=kids)
    r = dict(state="PROTECTED", owned="1")
    q = dict(t=start.isoformat(), bp="342", ap="342.01", bs=1, **{"as": 1}, ax="V", bx="V", c=["R"])

    def step(work, claims, now=start):
        return next_action(
            order, parent, r, work, claims, dict(is_open=True, timestamp=now.isoformat()), q, now
        )

    assert step({"tp", "sl"}, {}) == "CANCEL_PAIR"
    cancel = {"cancel": ["tp", "sl"]}
    assert step({"tp", "sl"}, cancel) == "RECONCILE"
    for k in kids:
        k["status"] = "canceled"
    assert step({"unknown"}, cancel) == "RECONCILE"
    assert step(set(), cancel) == "CLOSE"
    assert step(set(), cancel, start + timedelta(seconds=11)) == "EXIT_PENDING"
    assert step(set(), cancel, end) == "EXIT_PENDING"
    assert step(set(), cancel | {"close": True}) == "LOOKUP_CLOSE"
    kids[1].update(status="filled", filled_qty="1")
    r.update(state="CLOSED", owned="0")
    assert step(set(), cancel) == "CLOSED"
