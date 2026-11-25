"""ALT-MOM-01 v1.0.0: deterministic point-in-time research, no order authority."""

from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, localcontext
from decimal import Decimal as D
from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo

import pandas_market_calendars as calendars
from pydantic import AwareDatetime, Field

from app.research.decisions import Frozen, digest

ET = ZoneInfo("America/New_York")
ID = "ALT-MOM-01"
VERSION = "1.0.0"
CONFIG = (
    b'{"id":"ALT-MOM-01","version":"1.0.0","status":"RESEARCH_ONLY","asset":"US_LISTED_COMMON",'
    b'"minPrice":"20","adv20":"20000000","spySma":200,"fast":50,"slow":200,"rise":20,'
    b'"rsDays":126,"excess":"0.05","highDays":252,"near":"0.85","breakoutDays":20,'
    b'"buffer":"0.001","volume":"1.25","earningsSessions":7,"entryET":"09:45",'
    b'"cancelET":"10:00","maxGap":"0.005","maxSpread":"0.0015","atr":"WILDER_14",'
    b'"distance":"2","minD":"0.03","maxD":"0.08","targetR":"2","hold":15,"risk":"0.005",'
    b'"position":"0.20","heat":"0.02","slots":5,"sector":"0.35","dailyPause":"0.02",'
    b'"drawdownPause":"0.08","minStartingEquity":"10000","leverage":false,"short":false}'
)
EXECUTION_PROFILE = "PER_FILL_OCO_SELL_CEILING_CLOSE_MINUS_15_CUTOFF_5_V1"


class Bar(Frozen):
    session: date
    knownAt: AwareDatetime
    open: D = Field(gt=0)
    high: D = Field(gt=0)
    low: D = Field(gt=0)
    close: D = Field(gt=0)
    volume: int = Field(ge=0, strict=True)


class Security(Frozen):
    assetId: str = Field(min_length=1)
    ticker: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")
    kind: str
    usListed: bool
    knownAt: AwareDatetime
    earningsKnownAt: AwareDatetime
    earningsCoverageThrough: date
    scheduledEarnings: tuple[date, ...]
    bars: tuple[Bar, ...]


class Batch(Frozen):
    session: date
    decisionAt: AwareDatetime
    warmupStart: date
    universeAsOf: AwareDatetime
    universeRef: str = Field(min_length=1)
    earningsRef: str = Field(min_length=1)
    barsRef: str = Field(min_length=1)
    adjustment: Literal["POINT_IN_TIME_SPLIT_CONSISTENT"]
    spy: tuple[Bar, ...]
    securities: tuple[Security, ...]


@lru_cache(maxsize=32)
def schedule(start, end):
    from datetime import timedelta

    rows = calendars.get_calendar("NYSE").schedule(
        start_date=start, end_date=end + timedelta(days=30)
    )
    return {k.date(): v.to_pydatetime() for k, v in rows.market_close.items()}


def check_bars(rows, dates, closes, at):
    if [b.session for b in rows] != dates or any(
        not closes[b.session] <= b.knownAt <= at
        or not b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
        for b in rows
    ):
        raise ValueError("BAR_COVERAGE_OR_VINTAGE_INVALID")


def atr(rows):
    ranges = [
        max(b.high - b.low, abs(b.high - a.close), abs(b.low - a.close))
        for a, b in zip(rows, rows[1:])
    ]
    value = sum(ranges[:14]) / 14
    for x in ranges[14:]:
        value = (13 * value + x) / 14
    return value


def technical_screen(data, spy):
    """Price/volume arithmetic only; callers must validate vintage and identity."""
    why = []
    with localcontext() as ctx:
        ctx.prec = 60
        c = data[-1].close
        rs = c / data[-127].close - spy[-1].close / spy[-127].close
        fast = sum(x.close for x in data[-50:]) / 50
        slow = sum(x.close for x in data[-200:]) / 200
        prior = sum(x.close for x in data[-220:-20]) / 200
        adv = sum(x.close * x.volume for x in data[-20:]) / 20
        high = max(x.high for x in data[-252:])
        top = max(x.high for x in data[-21:-1])
        vol = sum(x.volume for x in data[-21:-1]) / D(20)
        for ok, reason in [
            (c >= 20, "PRICE"),
            (adv >= 20000000, "LIQUIDITY"),
            (c > fast > slow, "TREND"),
            (slow > prior, "SMA_DIRECTION"),
            (rs >= D(".05"), "RELATIVE_STRENGTH"),
            (c >= D(".85") * high, "OFF_HIGH"),
            (c >= top * D("1.001"), "NO_BREAKOUT"),
            (vol > 0 and data[-1].volume >= D("1.25") * vol, "VOLUME"),
        ]:
            if not ok:
                why.append(reason)
        return why, dict(
            close=str(c),
            rs126=str(rs),
            sma50=str(fast),
            sma200=str(slow),
            priorSma200=str(prior),
            adv20=str(adv),
            high252=str(high),
            priorHigh20=str(top),
            priorAvgVolume20=str(vol),
            atr14=str(atr(data)),
        )


def scan(b: Batch):
    from hashlib import sha256

    closes = schedule(b.warmupStart, b.session)
    dates = [d for d in closes if d <= b.session]
    future = [d for d in closes if d > b.session]
    if (
        b.session not in closes
        or len(dates) < 252
        or len(future) < 15
        or b.decisionAt.astimezone(ET).date() != b.session
        or b.decisionAt < closes[b.session]
        or b.universeAsOf > b.decisionAt
    ):
        raise ValueError("SIGNAL_SESSION_OR_UNIVERSE_INVALID")
    check_bars(b.spy, dates, closes, b.decisionAt)
    for attr in ("assetId", "ticker"):
        if len({getattr(s, attr) for s in b.securities}) != len(b.securities):
            raise ValueError("AMBIGUOUS_UNIVERSE")
    source = digest(b.model_dump(mode="json"))
    config = sha256(CONFIG).hexdigest()
    rows = []
    matches = []
    with localcontext() as ctx:
        ctx.prec = 60
        spy = b.spy
        regime = spy[-1].close * 200 > sum(x.close for x in spy[-200:])
        for s in b.securities:
            why = []
            measure = {}
            if s.knownAt > b.decisionAt:
                why.append("MEMBERSHIP_UNKNOWN")
            if not s.usListed or s.kind != "COMMON_STOCK":
                why.append("OUTSIDE_UNIVERSE")
            if not regime:
                why.append("SPY_REGIME")
            if s.earningsKnownAt > b.decisionAt or s.earningsCoverageThrough < future[6]:
                why.append("EARNINGS_UNKNOWN")
            elif any(b.session < e <= future[6] for e in s.scheduledEarnings):
                why.append("EARNINGS_SOON")
            try:
                check_bars(s.bars, dates, closes, b.decisionAt)
            except ValueError as e:
                why.append(str(e))
            else:
                failures, measure = technical_screen(s.bars, spy)
                why.extend(failures)
            row = dict(assetId=s.assetId, ticker=s.ticker, reasons=why, measurements=measure)
            rows.append(row)
            if not why:
                matches.append(
                    row | dict(signalId=digest([ID, VERSION, config, source, s.assetId]))
                )
        matches.sort(key=lambda r: (-D(r["measurements"]["rs126"]), r["ticker"]))
    return dict(
        strategyId=ID,
        version=VERSION,
        configDigest=config,
        sourceDigest=source,
        status="RESEARCH_ONLY",
        signalSession=b.session.isoformat(),
        entrySession=future[0].isoformat(),
        session15=future[14].isoformat(),
        evaluated=rows,
        ranked=matches,
    )


def planned_prices(close, atr14, bid, ask, tick):
    """Research at the scheduled decision; caller supplies fresh eligible quote and tick."""
    if any(not x.is_finite() or x <= 0 for x in (close, atr14, bid, ask, tick)) or ask < bid:
        raise ValueError("INVALID_QUOTE")
    limit = (close * D("1.005") / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    if ask > limit or (ask - bid) * 2 > (ask + bid) * D(".0015"):
        raise ValueError("PRICE_OR_SPREAD")
    return bracket_prices(close, atr14, tick)


def bracket_prices(close, atr14, tick):
    """Exact prior-close bracket terms; does not attest to an opening quote."""
    if any(not x.is_finite() or x <= 0 for x in (close, atr14, tick)):
        raise ValueError("INVALID_REFERENCE")
    limit = (close * D("1.005") / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    distance = 2 * atr14
    if not limit * D(".03") <= distance <= limit * D(".08"):
        raise ValueError("ATR_DISTANCE")
    stop = ((limit - distance) / tick).to_integral_value(rounding=ROUND_CEILING) * tick
    target = ((limit + 2 * distance) / tick).to_integral_value(rounding=ROUND_CEILING) * tick
    if not limit * D(".03") <= limit - stop <= limit * D(".08"):
        raise ValueError("ROUNDED_ATR_DISTANCE")
    return limit, stop, target


def shares(equity, limit, stop, cash, sector_used, open_risk, slots_used, fees):
    """Inputs are reconciled capacities incl. commitments; fixed fee bound reserved in cash."""
    if (
        not all(
            v.is_finite() and v >= 0
            for v in (equity, limit, stop, cash, sector_used, open_risk, fees)
        )
        or not 0 < stop < limit
        or type(slots_used) is not int
        or slots_used < 0
    ):
        raise ValueError("INVALID_BOOK")
    if slots_used >= 5:
        return 0
    d = limit - stop
    return max(
        0,
        int(
            min(
                D(".005") * equity / d,
                D(".20") * equity / limit,
                (cash - fees) / limit,
                (D(".35") * equity - sector_used) / limit,
                (D(".02") * equity - open_risk) / d,
            )
        ),
    )


def execution_metrics(price, stop, target, qty, fees):
    """Signed distances are measured from the actual or planned buy, never move the exits."""
    if (
        type(qty) is not int
        or qty <= 0
        or not all(v.is_finite() for v in (price, stop, target, fees))
        or min(price, stop) <= 0
        or stop >= target
        or fees < 0
    ):
        raise ValueError("INVALID_EXECUTION_ECONOMICS")
    distance = price - stop
    return dict(
        distanceUsd=str(distance),
        distanceFraction=str(distance / price),
        rewardToRisk=str((target - price) / distance) if distance > 0 else None,
        positionRiskUsd=str(max(D(0), distance) * qty),
        requiredBuyingPowerUsd=str(qty * price + fees),
        distanceEligible=price * D(".03") <= distance <= price * D(".08") and target > price,
    )


def exit_window(day):
    """Both simulation and Paper use the regular NYSE close, not a fixed wall-clock close."""
    from datetime import timedelta

    close = schedule(day, day).get(day)
    if not close:
        raise ValueError("NOT_A_REGULAR_SESSION")
    return close - timedelta(minutes=15), close - timedelta(minutes=5)


def entry_pause(equity, prior_close_equity, peak_equity, drawdown_latched):
    """Use flow-adjusted marks. Only explicit reauthorization clears the latch."""
    if (
        not all(x.is_finite() and x > 0 for x in (equity, prior_close_equity, peak_equity))
        or peak_equity < equity
    ):
        raise ValueError("INVALID_PORTFOLIO_MARK")
    if drawdown_latched or equity <= peak_equity * D(".92"):
        return "DRAWDOWN_REAUTHORIZATION_REQUIRED"
    if equity <= prior_close_equity * D(".98"):
        return "DAILY_LOSS_PAUSE"
    return None


def exit_bar(bar, stop, target):
    """Modeled gross exit for a full bar with already-active protection.

    Never pass the entry-day daily bar for a 09:45 fill. Pre-entry prints
    and prints before confirmed protection cannot elect these exits.
    Execution costs are applied separately.
    """
    if (
        not 0 < stop < target
        or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
    ):
        raise ValueError("INVALID_EXIT_BAR")
    if bar.open <= stop:
        return "GAP_STOP", bar.open
    if bar.open >= target:
        return "TARGET", target
    if bar.low <= stop:
        return ("AMBIGUOUS_STOP_FIRST" if bar.high >= target else "STOP"), stop
    if bar.high >= target:
        return "TARGET", target
    return "OPEN", None


class OpeningQuote(Frozen):
    assetId: str
    asOf: AwareDatetime
    receivedAt: AwareDatetime
    validUntil: AwareDatetime
    bid: D = Field(gt=0)
    ask: D = Field(gt=0)
    tick: D = Field(gt=0)
    sector: str = Field(min_length=1)
    feeBound: D = Field(ge=0)
    sourceRef: str = Field(min_length=1)


class SellLeg(Frozen):
    nativeId: str = Field(min_length=1)
    parentId: str = Field(min_length=1)
    role: Literal["TARGET", "STOP"]
    state: Literal["WORKING", "PARTIAL", "FILLED", "CANCELED", "UNKNOWN"]
    qty: int = Field(gt=0, strict=True)
    executed: int = Field(ge=0, strict=True)
    ocoGroup: str | None = None


def due_exit_step(
    *,
    parent_id,
    parent_terminal,
    bought,
    owned,
    sells,
    working_sell_ids,
    cancel_claims,
    close_claimed,
    authorized,
    before_cutoff,
    due,
):
    """Research decision on independently corroborated activities and inventory."""
    if close_claimed:
        return "LOOKUP_CLOSING_SELL", None
    if not due:
        return "KEEP_PROTECTION", None
    if not before_cutoff:
        return "EXIT_PENDING", None
    if not authorized:
        return "ALERT_RECONCILE", None
    ids = {s.nativeId for s in sells}
    if (
        not parent_id
        or not parent_terminal
        or type(bought) is not int
        or type(owned) is not int
        or not 0 <= owned <= bought
        or len(ids) != len(sells)
        or not set(cancel_claims) <= ids
        or not set(working_sell_ids) <= ids
        or any(
            s.parentId != parent_id
            or s.qty > bought
            or s.executed > s.qty
            or s.state == "UNKNOWN"
            or (s.state == "FILLED" and s.executed != s.qty)
            for s in sells
        )
        or owned != bought - sum(s.executed for s in sells)
    ):
        return "OWNERSHIP_OR_ORDER_UNKNOWN", None
    active = {s.nativeId for s in sells if s.state in {"WORKING", "PARTIAL"}}
    if active != set(working_sell_ids) or active & set(cancel_claims):
        return "RECONCILE_CANCELLATION", None
    if owned and (
        {s.role for s in sells} != {"TARGET", "STOP"}
        or any(sum(s.qty for s in sells if s.role == role) != bought for role in ("TARGET", "STOP"))
    ):
        return "PROTECTION_HISTORY_UNKNOWN", None
    # Only a previously verified native OCO link can attribute a sibling's
    # cancellation. Never infer a link from ticker, quantity, or timing.
    linked = {}
    for s in sells:
        if s.ocoGroup:
            linked.setdefault(s.ocoGroup, []).append(s)
    if any(
        len(pair) != 2 or {s.role for s in pair} != {"TARGET", "STOP"} for pair in linked.values()
    ):
        return "PROTECTION_HISTORY_UNKNOWN", None
    attributed = set(cancel_claims)
    for pair in linked.values():
        if any(s.nativeId in cancel_claims or s.state == "FILLED" for s in pair):
            attributed.update(s.nativeId for s in pair)
    if any(s.state == "CANCELED" and s.nativeId not in attributed for s in sells) and owned:
        return "UNATTRIBUTED_CANCEL", None
    if active:
        # Give a partially elected child priority; cancel target before stop when both work.
        if not owned or any(s.state == "PARTIAL" for s in sells):
            return "RECONCILE_ELECTED_EXIT", None
        leg = min(
            (s for s in sells if s.nativeId in active),
            key=lambda s: (s.role != "TARGET", s.nativeId),
        )
        return "CANCEL_OWN_EXIT", leg.nativeId
    if not owned:
        return "FLAT", None
    if not sells or {s.role for s in sells} != {"TARGET", "STOP"} or not cancel_claims:
        return "PROTECTION_HISTORY_UNKNOWN", None
    return "SELL_VERIFIED_REMAINDER_WITH_GAP", owned


class TimedExitObservation(Frozen):
    at: AwareDatetime
    sourceRef: str = Field(min_length=1)
    parentTerminal: bool
    bought: int = Field(ge=0, strict=True)
    owned: int = Field(ge=0, strict=True)
    exits: tuple[SellLeg, ...]
    workingSellIds: tuple[str, ...]
    authorized: bool
    closingFilled: int = Field(default=0, ge=0, strict=True)
    closingFillRef: str | None = None


def exit_trace(parent_id, due, cutoff, observations):
    """Replay corroborated observations for one explicitly bounded transition.

    Gap starts conservatively at a stop cancellation claim, not at a DELETE
    acknowledgement. A missed cutoff limits writes, not the actual gap.
    """
    if (
        due.utcoffset() is None
        or cutoff.utcoffset() is None
        or not due < cutoff
        or due.astimezone(ET).date() != cutoff.astimezone(ET).date()
    ):
        raise ValueError("INVALID_EXIT_WINDOW")
    cancels = set()
    close_qty = None
    gap = None
    last = None
    events = []
    filled = 0
    observations = tuple(observations)
    for o in observations:
        if last and o.at <= last:
            raise ValueError("UNORDERED_EXIT_OBSERVATION")
        last = o.at
        if o.closingFilled:
            if (
                not o.closingFillRef
                or close_qty is None
                or not filled <= o.closingFilled <= close_qty
            ):
                raise ValueError("UNBOUND_CLOSING_FILL")
            filled = o.closingFilled
        if o.closingFilled != filled:
            raise ValueError("CLOSING_FILL_REGRESSION")
        if close_qty is not None and (
            o.owned != close_qty - filled
            or o.owned != o.bought - filled - sum(s.executed for s in o.exits)
        ):
            action, arg = "OWNERSHIP_OR_ORDER_UNKNOWN", None
        elif close_qty is not None and o.owned == 0 and not o.workingSellIds and o.parentTerminal:
            action, arg = "FLAT", None
        else:
            action, arg = due_exit_step(
                parent_id=parent_id,
                parent_terminal=o.parentTerminal,
                bought=o.bought,
                owned=o.owned,
                sells=o.exits,
                working_sell_ids=o.workingSellIds,
                cancel_claims=cancels,
                close_claimed=close_qty is not None,
                authorized=o.authorized,
                before_cutoff=o.at < cutoff,
                due=o.at >= due,
            )
        if action == "CANCEL_OWN_EXIT":
            cancels.add(arg)
            if gap is None and any(
                s.nativeId == arg and (s.role == "STOP" or s.ocoGroup) for s in o.exits
            ):
                gap = o.at
        if action == "SELL_VERIFIED_REMAINDER_WITH_GAP":
            close_qty = arg
        events.append(
            dict(at=o.at.isoformat(), observation=o.sourceRef, action=action, argument=arg)
        )
        if action in {
            "FLAT",
            "OWNERSHIP_OR_ORDER_UNKNOWN",
            "UNATTRIBUTED_CANCEL",
            "PROTECTION_HISTORY_UNKNOWN",
        }:
            break
    flat = bool(events and events[-1]["action"] == "FLAT")
    return dict(
        kind="MODELED_EXIT_TRANSITION",
        events=events,
        gapStart=gap.isoformat() if gap else None,
        gapEnd=last.isoformat() if flat and gap else None,
        finalState="FLAT"
        if flat
        else "EXIT_PENDING"
        if last and last >= cutoff
        else "RESIDUAL_OR_UNKNOWN",
    )


class OpeningBook(Frozen):
    """Replay capacities at the decision; all pending commitments already reserved."""

    startingEquity: D = Field(gt=0)
    equity: D = Field(gt=0)
    priorCloseEquity: D = Field(gt=0)
    peakEquity: D = Field(gt=0)
    drawdownLatched: bool
    availableSettledCash: D = Field(ge=0)
    openStopRisk: D = Field(ge=0)
    occupiedAssets: tuple[str, ...]
    sectorExposure: dict[str, D]
    sourceRef: str = Field(min_length=1)


def allocate(
    batch: Batch,
    at: datetime,
    quotes: tuple[OpeningQuote, ...],
    book: OpeningBook,
    *,
    regime_confirmed: bool,
    quote_cutoff: datetime | None = None,
    entry_policy=None,
):
    """One portfolio, one T+1 decision at the policy minute. Plans, not fills."""
    from app.research import entry_timing as timing

    entry_policy = entry_policy or {}
    result = scan(batch)
    local = at.astimezone(ET)
    if (
        at.utcoffset() is None
        or local.date().isoformat() != result["entrySession"]
        or at != timing.start(at, entry_policy)
    ):
        raise ValueError("NEXT_SESSION_0945_REQUIRED")
    by_asset = {q.assetId: q for q in quotes}
    observed = quote_cutoff or at
    if observed < at or observed.astimezone(ET).replace(second=0, microsecond=0) != local:
        raise ValueError("OPENING_QUOTE_WINDOW_MISMATCH")
    occupied = set(book.occupiedAssets)
    sector = dict(book.sectorExposure)
    if (
        len(by_asset) != len(quotes)
        or len(occupied) != len(book.occupiedAssets)
        or any(not n.is_finite() or n < 0 for n in sector.values())
    ):
        raise ValueError("AMBIGUOUS_OPENING_INPUT")
    cash = book.availableSettledCash
    risk = book.openStopRisk
    pause = entry_pause(book.equity, book.priorCloseEquity, book.peakEquity, book.drawdownLatched)
    decisions = []
    for r in result["ranked"]:
        asset = r["assetId"]
        q = by_asset.get(asset)
        item = dict(signalId=r["signalId"], assetId=asset, ticker=r["ticker"])
        if book.startingEquity < 10000:
            why = "STARTING_CAPITAL"
        elif pause:
            why = pause
        elif regime_confirmed is not True:
            why = "REGIME_UNCONFIRMED"
        elif asset in occupied:
            why = "ALREADY_HELD_OR_RESERVED"
        elif (
            not q
            or not q.asOf <= q.receivedAt <= observed < q.validUntil
            or q.asOf.astimezone(ET).date() != local.date()
            or (timing.fields(entry_policy) and q.asOf < at)
        ):
            why = "EXECUTABLE_QUOTE_UNKNOWN"
        elif q.sector not in sector:
            why = "SECTOR_EXPOSURE_UNKNOWN"
        else:
            try:
                lim, stop, target = planned_prices(
                    D(r["measurements"]["close"]),
                    D(r["measurements"]["atr14"]),
                    q.bid,
                    q.ask,
                    q.tick,
                )
                n = shares(
                    book.equity, lim, stop, cash, sector[q.sector], risk, len(occupied), q.feeBound
                )
                if not n:
                    raise ValueError("PORTFOLIO_CAPACITY")
                occupied.add(asset)
                sector[q.sector] += n * lim
                cash -= n * lim + q.feeBound
                risk += n * (lim - stop)
                decisions.append(
                    item
                    | dict(
                        state="MODELED_ENTRY_PLAN",
                        roundedEconomics=execution_metrics(lim, stop, target, n, q.feeBound),
                        units=n,
                        limitUsd=str(lim),
                        stopUsd=str(stop),
                        targetUsd=str(target),
                        feeBoundUsd=str(q.feeBound),
                        quoteRef=q.sourceRef,
                        cancelAt=local.replace(hour=10, minute=0).isoformat(),
                    )
                )
                continue
            except ValueError as exc:
                why = str(exc)
        decisions.append(item | dict(state="SKIPPED", reason=why))
    return dict(
        **timing.fields(entry_policy),
        protocol="ALT-MOM-01_OPENING_REPLAY_V1",
        executionProfile=EXECUTION_PROFILE,
        sourceDigest=result["sourceDigest"],
        configDigest=result["configDigest"],
        openingDigest=digest(
            [
                EXECUTION_PROFILE,
                at.isoformat(),
                regime_confirmed,
                book.model_dump(mode="json"),
                [q.model_dump(mode="json") for q in quotes],
            ]
        ),
        decisions=decisions,
    )
