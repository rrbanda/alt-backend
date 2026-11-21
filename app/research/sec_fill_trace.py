"""STRAT-002 development sensitivity: one funded DAY entry and per-fill stop latency.

Uses displayed quote depth as a fill assumption. No closing-auction fill is
inferred from a closing quote. Unresolved units stay in the result.
"""

from datetime import timedelta
from decimal import Decimal as D

from app.research.sec_portfolio import terms
from app.research.sec_yoy import ET, comparison
from app.services.strategy_execution_policy import ProtectedEntry, within_bounds


def trace(
    market,
    ticks,
    *,
    entry_day,
    close_at,
    exit_close,
    funded_units,
    fee,
    slip,
    entry_delay: timedelta,
    stop_delay: timedelta | None,
    max_tape_gap: timedelta,
):
    bound, stop = terms(market)
    pair = comparison(market.filing)
    if (
        not pair
        or pair[0] <= pair[1]
        or market.warmup[-1].session >= entry_day
        or type(funded_units) is not int
        or funded_units < 1
        or not all(x.is_finite() and x >= 0 for x in (fee, slip))
        or entry_delay < timedelta(0)
        or max_tape_gap <= timedelta(0)
        or (stop_delay is not None and stop_delay < timedelta(0))
    ):
        raise ValueError("Invalid funded trace inputs")
    from app.services.sec_sessions import entry_window

    opening, close = entry_window(market.filing.filed)
    from app.services.timed_exit_review import session_twenty

    if (
        opening.astimezone(ET).date() != entry_day
        or close != close_at
        or exit_close != session_twenty(entry_day)
    ):
        raise ValueError("Incorrect filing calendar")
    import pandas_market_calendars as calendars

    hours = calendars.get_calendar("NYSE").schedule(
        start_date=entry_day, end_date=exit_close.astimezone(ET).date()
    )
    spans = {
        d.date(): (r.market_open.to_pydatetime(), r.market_close.to_pydatetime())
        for d, r in hours.iterrows()
    }
    days = list(spans)
    remaining = funded_units
    decision = None
    lots = []
    entry_cost = proceeds = D(0)
    gap_ticks = 0
    entered = exited = 0
    prior = None
    for q in ticks:
        if (
            q.cik != market.filing.cik
            or (prior and q.at <= prior)
            or q.at < opening
            or q.at > exit_close
        ):
            raise ValueError("Invalid trace ordering or instrument")
        d = q.at.astimezone(ET).date()
        if d not in spans or not spans[d][0] <= q.at <= spans[d][1]:
            raise ValueError("Quote outside regular session")
        if entered == exited and not remaining:
            break
        last = prior or opening
        last_day = last.astimezone(ET).date()
        if d == last_day:
            sparse = q.at - last > max_tape_gap
        else:
            sparse = (
                days.index(d) != days.index(last_day) + 1
                or spans[last_day][1] - last > max_tape_gap
                or q.at - spans[d][0] > max_tape_gap
            )
        if sparse:
            return dict(
                state="TAPE_COVERAGE_UNKNOWN", entered=entered, exited=exited, netPnlUsd=None
            )
        prior = q.at
        bid, ask = D(q.bid), D(q.ask)
        if not 0 < bid <= ask:
            raise ValueError("Invalid quote")
        if decision is None:
            if q.at >= close or not within_bounds(
                ProtectedEntry(bound, stop), D(market.openUsd), bid, ask
            ):
                return {"state": "ENTRY_BLOCKED", "entered": 0, "exited": 0}
            decision = q.at
            continue
        depth = q.bidUnits
        for lot in lots:
            if not lot["left"]:
                continue
            if lot["working"] is None or q.at < lot["working"]:
                if bid <= stop:
                    gap_ticks += 1
                continue
            lot["triggered"] |= bid <= stop
            if lot["triggered"] and depth:
                n = min(depth, lot["left"])
                if bid - slip <= 0:
                    raise ValueError("Invalid modeled sell")
                proceeds += n * (bid - slip) - (fee if not lot["sold"] else 0)
                lot["sold"] += n
                lot["left"] -= n
                depth -= n
                exited += n
        if (
            remaining
            and q.at < close
            and q.at >= decision + entry_delay
            and ask + slip <= bound
            and q.askUnits
        ):
            n = min(q.askUnits, remaining)
            entry_cost += n * (ask + slip) + (fee if not entered else 0)
            remaining -= n
            entered += n
            lots.append(
                dict(
                    left=n,
                    sold=0,
                    triggered=False,
                    working=None if stop_delay is None else q.at + stop_delay,
                )
            )
    if prior is None or (remaining and prior < close):
        raise ValueError("DAY expiry not evidenced")
    return dict(
        state="OPEN_OR_EXIT_UNCONFIRMED" if entered > exited else "FLAT" if entered else "NO_FILL",
        entered=entered,
        exited=exited,
        remainingOwned=entered - exited,
        entryUnfilled=remaining,
        stopOrders=len(lots),
        gapBreachLotQuotes=gap_ticks,
        netPnlUsd=str(proceeds - entry_cost) if entered and entered == exited else None,
    )
