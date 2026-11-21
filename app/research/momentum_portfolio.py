"""ALT-MOM-01 chronological, shared-cash simulation. All executions are modeled."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from decimal import localcontext
from typing import Literal

from pydantic import AwareDatetime, Field

from app.research import alt_mom as strategy
from app.research import momentum_bracket as native
from app.research.decisions import Frozen, digest


class Tick(Frozen):
    assetId: str
    at: AwareDatetime
    bid: D = Field(gt=0)
    ask: D = Field(gt=0)
    bidShares: int = Field(ge=0, strict=True)
    askShares: int = Field(ge=0, strict=True)
    trade: D | None = Field(default=None, gt=0)


class EarningsUpdate(Frozen):
    assetId: str
    knownAt: AwareDatetime
    eventSession: date


class CorporateAction(Frozen):
    id: str = Field(min_length=1)
    assetId: str
    kind: Literal["SPLIT", "CASH_DIVIDEND"]
    exDate: date
    knownAt: AwareDatetime
    sourceRef: str = Field(min_length=1)
    newRate: int = Field(default=1, gt=0, strict=True)
    oldRate: int = Field(default=1, gt=0, strict=True)
    cashPerShare: D = Field(default=D(0), ge=0)
    payable: date | None = None
    # Alpaca grouped orders have DNR/DNC behavior. Re-scaled protection must
    # be observed; a split announcement alone does not prove working exits.
    confirmedStop: D | None = None
    confirmedTarget: D | None = None
    protectionRef: str | None = None


class Day(Frozen):
    signal: strategy.Batch
    session: date
    opening: tuple[strategy.OpeningQuote, ...]
    tape: tuple[Tick, ...]
    earnings: tuple[EarningsUpdate, ...] = ()
    coveredAssets: tuple[str, ...]
    closingMarks: dict[str, D]
    tapeRef: str = Field(min_length=1)
    actionsRef: str = Field(min_length=1)
    actionAffectedAssets: tuple[str, ...]
    actions: tuple[CorporateAction, ...] = ()
    spyTotalReturn: D | None = Field(default=None, gt=-1)
    matchedPassiveReturn: D | None = Field(default=None, gt=-1)
    benchmarkSourceRef: str | None = None
    # Dated adapter observations for replay fault injection. Defaults are the
    # cost/latency model. A rejection is never converted into a favorable fill.
    rejectedEntries: tuple[str, ...] = ()
    failedProtection: tuple[str, ...] = ()
    unknownProtection: tuple[str, ...] = ()
    unknownExitCancels: tuple[str, ...] = ()
    # Synthetic, session-long exchange halt. A mark is not executable liquidity.
    haltedAssets: tuple[str, ...] = ()
    lostEntryAcks: tuple[str, ...] = ()


class Assumptions(Frozen):
    perShareFee: D = Field(ge=0)
    adverseSlipUsd: D = Field(ge=0)
    entryDelayMs: int = Field(ge=0, strict=True)
    protectionDelayMs: int = Field(ge=0, strict=True)
    cancelDelayMs: int = Field(ge=0, strict=True)
    exitStartMinutesBeforeClose: Literal[15] = 15
    exitCutoffMinutesBeforeClose: Literal[5] = 5
    costSourceRef: str = Field(min_length=1)


class Study(Frozen):
    strategyId: Literal["ALT-MOM-01"]
    version: Literal["1.0.0"]
    startingCash: D = Field(ge=10000)
    assumptions: Assumptions
    executionProfile: Literal["SYNTHETIC_NATIVE_BRACKET_V1"] | None = None
    days: tuple[Day, ...] = Field(min_length=1)


def replay(study: Study):
    with localcontext() as ctx:
        ctx.prec = 60
        return _replay(study)


def _replay(study):
    a = study.assumptions
    if a.exitCutoffMinutesBeforeClose >= a.exitStartMinutesBeforeClose:
        raise ValueError("INVALID_EXIT_WINDOW")
    cash = prior = peak = study.startingCash
    unsettled = []
    positions = {}
    entries = {}
    trades = []
    curve = []
    events = []
    last_day = None
    latched = False
    spy_value = matched_value = study.startingCash
    full_benchmarks = True
    max_dd = D(0)
    plans = {}
    applied = set()
    incidents = []
    frozen = False
    brackets = {}
    bracket_mode = study.executionProfile == native.PROFILE

    def log(at, asset, kind, **more):
        events.append(dict(at=at.isoformat(), assetId=asset, state=kind, **more))

    for day in study.days:
        d = day.session
        cal = strategy.schedule(day.signal.session, d)
        dates = sorted(cal)
        if (
            d not in cal
            or dates.index(d) == 0
            or dates[dates.index(d) - 1] != day.signal.session
            or (last_day and last_day != day.signal.session)
        ):
            raise ValueError("NONCONTIGUOUS_SESSIONS")
        last_day = d
        next_day = dates[dates.index(d) + 1]
        close = cal[d]
        start = datetime.combine(d, time(9, 30), strategy.ET)
        decision = start + timedelta(minutes=15)
        cancel = start + timedelta(minutes=30)
        due, cutoff = strategy.exit_window(d)
        lag = timedelta(milliseconds=a.cancelDelayMs)
        cash += sum(n for dt, n in unsettled if dt <= d)
        unsettled = [(dt, n) for dt, n in unsettled if dt > d]
        marks = {}
        daily_pause = False
        ranked = strategy.scan(day.signal)
        relevant = set(positions) | {r["assetId"] for r in ranked["ranked"]}
        if not relevant <= set(day.coveredAssets):
            raise ValueError("INCOMPLETE_INTRADAY_DATA")
        affected = set(day.actionAffectedAssets)
        halted = set(day.haltedAssets)
        if day.lostEntryAcks and not bracket_mode:
            raise ValueError("LOST_ACK_REQUIRES_NATIVE_REPLAY")
        if halted.intersection(x.assetId for x in day.tape):
            raise ValueError("HALTED_ASSET_HAS_EXECUTABLE_TAPE")
        for asset in sorted(halted):
            log(start, asset, "SESSION_HALTED")
        if relevant & (affected - {e.assetId for e in day.actions}):
            raise ValueError("CORPORATE_ACTION_REPLAY_REQUIRED")
        for e in day.actions:
            if e.id in applied or e.exDate != d or e.knownAt > start or e.assetId not in affected:
                raise ValueError("ACTION_ID_OR_VINTAGE_CONFLICT")
            applied.add(e.id)
            p = positions.get(e.assetId)
            if not p:
                continue
            if e.kind == "CASH_DIVIDEND":
                if not e.payable or e.payable < d or e.cashPerShare <= 0:
                    raise ValueError("DIVIDEND_TERMS_UNKNOWN")
                credit = p["qty"] * e.cashPerShare
                if e.payable == d:
                    cash += credit
                else:
                    unsettled.append((e.payable, credit))
                p["income"] = p.get("income", D(0)) + credit
                log(
                    start,
                    e.assetId,
                    "DIVIDEND_ENTITLEMENT",
                    usd=str(credit),
                    payable=str(e.payable),
                    source=e.sourceRef,
                )
            else:
                if bracket_mode:
                    raise ValueError("NATIVE_SPLIT_RECONCILIATION_REQUIRED")
                k = D(e.newRate) / D(e.oldRate)
                if (
                    not e.protectionRef
                    or p["stop"] / k != e.confirmedStop
                    or p["target"] / k != e.confirmedTarget
                    or p["phase"] != "WORKING"
                    or p["pending"]
                ):
                    raise ValueError("SPLIT_PROTECTION_RECONCILIATION_REQUIRED")
                for lot in p["lots"]:
                    qty = D(lot["qty"]) * k
                    if qty != int(qty):
                        raise ValueError("FRACTIONAL_SPLIT_ENTITLEMENT_UNKNOWN")
                    lot["qty"] = int(qty)
                    lot["price"] /= k
                p["qty"] = sum(lot["qty"] for lot in p["lots"])
                p["limit"] /= k
                p["stop"] = e.confirmedStop
                p["target"] = e.confirmedTarget
                log(start, e.assetId, "SPLIT_RECONCILED", units=p["qty"], source=e.protectionRef)
        if len({q.assetId for q in day.opening}) != len(day.opening):
            raise ValueError("AMBIGUOUS_OPENING_INPUT")
        earnings = {
            x.assetId: min([s for s in x.scheduledEarnings if s >= d], default=date.max)
            for x in day.signal.securities
            if x.earningsCoverageThrough >= next_day and x.earningsKnownAt <= decision
        }
        if not positions.keys() <= earnings.keys():
            raise ValueError("HELD_ASSET_EARNINGS_UNKNOWN")
        for p in positions.values():
            p["sessions"] += 1

        def value():
            if not positions.keys() <= marks.keys():
                raise ValueError("POSITION_MARK_UNKNOWN")
            return (
                cash
                + sum(n for _, n in unsettled)
                + sum(p["qty"] * marks[s] for s, p in positions.items())
            )

        def close_book(at, s, p, qty, price, reason):
            if bracket_mode:
                brackets[s].sell(at, qty, price, reason)
            proceeds = qty * (price - a.perShareFee)
            if proceeds < 0:
                raise ValueError("INVALID_SALE_PROCEEDS")
            unsettled.append((next_day, proceeds))
            p["sales"] += proceeds
            p["qty"] -= qty
            log(
                at,
                s,
                "EXIT_FILLED",
                units=qty,
                price=str(price),
                reason=reason,
                settles=next_day.isoformat(),
                remaining=p["qty"],
            )
            if not p["qty"]:
                pnl = p["sales"] + p.get("income", D(0)) - p["cost"]
                trades.append(
                    dict(
                        signalId=p["sid"],
                        assetId=s,
                        netUsd=str(pnl),
                        netR=str(pnl / p["initialRisk"]),
                        exit=reason,
                    )
                )
                del positions[s]
                log(at, s, "CLOSED", signalId=p["sid"], realizedNetUsd=str(pnl), positionUnits=0)

        def incident(at, s, reason):
            nonlocal frozen
            frozen = True
            key = (s, reason)
            if not any((i["assetId"], i["reason"]) == key for i in incidents):
                incidents.append(
                    dict(
                        at=at.isoformat(),
                        assetId=s,
                        reason=reason,
                        severity="CRITICAL",
                        recovery="RECONCILE",
                    )
                )
                log(at, s, "ALERT_RECONCILE", reason=reason)

        def quote(x):
            nonlocal cash
            s = x.assetId
            t = x.at
            if x.bid > x.ask:
                raise ValueError("CROSSED_QUOTE")
            marks[s] = x.bid
            p = positions.get(s)
            # Exits on shares protected before the current quote, never on a prior print.
            if p:
                if bracket_mode and p.get("activateAfter") and p["activateAfter"] < t:
                    brackets[s].activate(t)
                    for lot in p["lots"]:
                        lot["attach"] = "REQUESTED"
                        lot["ready"] = p["activateAfter"]
                    p["activateAfter"] = None
                for lot in p["lots"]:
                    if not lot["active"] and lot["ready"] < t and lot["attach"] == "REQUESTED":
                        lot["active"] = True
                        lot["attach"] = "MODELED_WORKING"
                        log(
                            t,
                            s,
                            "PROTECTION_CONFIRMED",
                            units=lot["qty"],
                            execution=lot["execution"],
                            stop=str(p["stop"]),
                            target=str(p["target"]),
                        )
                if (
                    p["phase"] == "CANCEL"
                    and t >= p["cancelAt"]
                    and not any(lot["qty"] and lot["elected"] for lot in p["lots"])
                ):
                    if s in day.unknownExitCancels:
                        p["phase"] = "CANCEL_UNKNOWN"
                        p["pending"] = True
                        incident(t, s, "EXIT_CANCEL_UNKNOWN")
                        return
                    log(t, s, "EXIT_ORDERS_CANCELED", remaining=p["qty"])
                    if bracket_mode:
                        brackets[s].liquidate(t, p["reason"] == "EARNINGS")
                    p["phase"] = "LIQUIDATE"
                    for lot in p["lots"]:
                        lot["active"] = False
                        lot["attach"] = "CANCELED"
                if p["phase"] in {"WORKING", "CANCEL"}:
                    liquidity = x.bidShares
                    for lot in p["lots"]:
                        if not lot["active"] or not lot["qty"]:
                            continue
                        if x.trade is not None and x.trade <= p["stop"]:
                            lot["elected"] = True
                        reason = (
                            "STOP"
                            if lot["elected"]
                            else "TARGET"
                            if x.bid - a.adverseSlipUsd >= p["target"]
                            else None
                        )
                        if reason and liquidity:
                            n = min(liquidity, lot["qty"])
                            price = x.bid - a.adverseSlipUsd if reason == "STOP" else p["target"]
                            if price <= 0:
                                raise ValueError("INVALID_MODELED_FILL")
                            lot["qty"] -= n
                            liquidity -= n
                            close_book(t, s, p, n, price, reason)
                elif p["phase"] == "LIQUIDATE" and not p["pending"] and x.bidShares and t < cutoff:
                    n = min(p["qty"], x.bidShares)
                    close_book(t, s, p, n, x.bid - a.adverseSlipUsd, p["reason"])
            e = entries.get(s)
            if e and e["after"] < t < cancel + lag and x.ask + a.adverseSlipUsd <= e["limit"]:
                n = min(e["left"], x.askShares)
                price = x.ask + a.adverseSlipUsd
                if n:
                    cost = n * (price + a.perShareFee)
                    if cost > cash:
                        raise ValueError("UNFUNDED_FILL")
                    cash -= cost
                    if s not in positions:
                        positions[s] = dict(
                            qty=0,
                            cost=D(0),
                            sales=D(0),
                            initialRisk=D(0),
                            limit=e["limit"],
                            sessions=1,
                            sid=e["sid"],
                            stop=e["stop"],
                            target=e["target"],
                            sector=e["sector"],
                            phase="WORKING",
                            pending=False,
                            lots=[],
                        )
                    p = positions[s]
                    p["qty"] += n
                    p["cost"] += cost
                    p["initialRisk"] += n * (e["limit"] - e["stop"])
                    metrics = strategy.execution_metrics(
                        price, p["stop"], p["target"], n, n * a.perShareFee
                    )
                    total_qty = sum(lot["qty"] for lot in p["lots"]) + n
                    total_basis = sum(lot["qty"] * lot["price"] for lot in p["lots"]) + n * price
                    avg = total_basis / total_qty
                    position_metrics = strategy.execution_metrics(
                        avg, p["stop"], p["target"], total_qty, total_qty * a.perShareFee
                    )
                    if not metrics["distanceEligible"]:
                        incident(t, s, "POST_FILL_DISTANCE_VIOLATION")
                    ready = t + timedelta(milliseconds=a.protectionDelayMs)
                    p["lots"].append(
                        dict(
                            ready=ready,
                            qty=n,
                            price=price,
                            active=False,
                            attach="REJECTED"
                            if s in day.failedProtection
                            else "UNKNOWN"
                            if s in day.unknownProtection
                            else "REQUESTED",
                            elected=False,
                            execution=digest([e["sid"], x.at.isoformat(), str(n)]),
                        )
                    )
                    e["left"] -= n
                    if bracket_mode:
                        brackets[s].buy(t, n, price)
                        if p["lots"][-1]["attach"] == "REQUESTED":
                            p["lots"][-1]["attach"] = "CONTINGENT"
                            if not e["left"]:
                                p["activateAfter"] = ready
                    log(
                        t,
                        s,
                        "ENTRY_PARTIAL" if e["left"] else "ENTRY_FILLED",
                        units=n,
                        price=str(price),
                        actualEconomics=metrics,
                        positionEconomics=position_metrics,
                        protectedAfter=None if bracket_mode else ready.isoformat(),
                    )
                    if p["lots"][-1]["attach"] in {"UNKNOWN", "REJECTED"}:
                        incident(t, s, "OCO_" + p["lots"][-1]["attach"])
                    if not e["left"]:
                        del entries[s]

        ordered = [
            (decision, 1, "OPEN", None),
            (cancel, 1, "CANCEL", None),
            (cancel + lag, 1, "TERMINAL", None),
            (due, 1, "DUE", None),
            (cutoff, 1, "CUTOFF", None),
        ]
        seen = set()
        prev = None
        for x in day.tape:
            if not start <= x.at <= close or (prev and x.at < prev) or (x.assetId, x.at) in seen:
                raise ValueError("INVALID_TAPE_ORDER")
            seen.add((x.assetId, x.at))
            prev = x.at
            ordered.append((x.at, 2, "QUOTE", x))
        for update in day.earnings:
            if not start <= update.knownAt <= close:
                raise ValueError("INVALID_EARNINGS_REVISION")
            ordered.append((update.knownAt, 0, "EARNINGS", update))
        for t, _, kind, x in sorted(ordered, key=lambda e: e[:2]):
            if kind == "EARNINGS":
                earnings[x.assetId] = x.eventSession
            elif kind == "OPEN":
                for q in day.opening:
                    if q.asOf <= q.receivedAt <= t < q.validUntil:
                        marks[q.assetId] = q.bid
                equity = value()
                peak = max(peak, equity)
                pause = strategy.entry_pause(equity, prior, peak, latched)
                latched |= pause == "DRAWDOWN_REAUTHORIZATION_REQUIRED"
                daily_pause |= bool(pause)
                exposure = {q.sector: D(0) for q in day.opening}
                for s, p in positions.items():
                    exposure[p["sector"]] = exposure.get(p["sector"], D(0)) + marks[s] * p["qty"]
                book = strategy.OpeningBook(
                    startingEquity=study.startingCash,
                    equity=equity,
                    priorCloseEquity=prior,
                    peakEquity=peak,
                    drawdownLatched=latched,
                    availableSettledCash=cash,
                    openStopRisk=sum(
                        (p["limit"] - p["stop"]) * p["qty"] for p in positions.values()
                    ),
                    occupiedAssets=tuple(positions),
                    sectorExposure=exposure,
                    sourceRef=digest([str(cash), str(equity), str(t)]),
                )
                quotes = {q.assetId: q for q in day.opening}
                # Remove newly earnings-blocked quotes before ranking/allocation consumes headroom.
                eligible = tuple(
                    q
                    for q in day.opening
                    if earnings.get(q.assetId, date.min) > dates[dates.index(d) + 6]
                    and q.assetId not in affected
                    and q.assetId not in halted
                )
                result = strategy.allocate(
                    day.signal, t, eligible, book, regime_confirmed=not daily_pause and not frozen
                )
                for row in result["decisions"]:
                    s = row["assetId"]
                    if s in halted and row["state"] == "SKIPPED":
                        row["reason"] = "SESSION_HALTED"
                    log(t, s, row["state"], signalId=row["signalId"], reason=row.get("reason"))
                    if row["state"] != "MODELED_ENTRY_PLAN":
                        continue
                    plans[row["signalId"]] = row
                    if s in day.rejectedEntries:
                        log(t, s, "ENTRY_REJECTED")
                        continue
                    if row["units"] * a.perShareFee > D(row["feeBoundUsd"]):
                        raise ValueError("INSUFFICIENT_FEE_BOUND")
                    if bracket_mode:
                        brackets[s] = native.Bracket(
                            row, quotes[s], t, date.fromisoformat(ranked["session15"]), log
                        )
                        brackets[s].enter(t, lost_ack=s in day.lostEntryAcks)
                    entries[s] = dict(
                        sid=row["signalId"],
                        left=row["units"],
                        limit=D(row["limitUsd"]),
                        stop=D(row["stopUsd"]),
                        target=D(row["targetUsd"]),
                        sector=quotes[s].sector,
                        after=t + timedelta(milliseconds=a.entryDelayMs),
                    )
            elif kind == "CANCEL":
                for s, e in entries.items():
                    if bracket_mode:
                        brackets[s].cancel_parent(t)
                    log(t, s, "CANCEL_ENTRY_REMAINDER", units=e["left"])
            elif kind == "TERMINAL":
                for s, e in entries.items():
                    if bracket_mode:
                        brackets[s].terminal_parent(t)
                        if s in positions and all(
                            lot["attach"] == "CONTINGENT" for lot in positions[s]["lots"]
                        ):
                            positions[s]["activateAfter"] = t + timedelta(
                                milliseconds=a.protectionDelayMs
                            )
                    log(t, s, "ENTRY_REMAINDER_CANCELED", units=e["left"])
                entries.clear()
            elif kind == "QUOTE":
                quote(x)
            if kind in {"DUE", "EARNINGS"} and due <= t < cutoff:
                for s, p in positions.items():
                    why = (
                        "TIME"
                        if p["sessions"] >= 15
                        else "EARNINGS"
                        if earnings.get(s, date.max) <= next_day
                        else None
                    )
                    if (
                        why
                        and s not in halted
                        and p["phase"] == "WORKING"
                        and not p["pending"]
                        and t + lag < cutoff
                        and all(lot["active"] for lot in p["lots"] if lot["qty"])
                        and not any(lot["qty"] and lot["elected"] for lot in p["lots"])
                    ):
                        if bracket_mode:
                            brackets[s].cancel_group(t, why == "EARNINGS")
                        p.update(phase="CANCEL", cancelAt=t + lag, reason=why)
                        log(t, s, "EXIT_CANCEL_REQUESTED", reason=why)
            if kind == "CUTOFF" or (kind == "EARNINGS" and t >= cutoff):
                for s, p in positions.items():
                    if (
                        p["sessions"] >= 15
                        or earnings.get(s, date.max) <= next_day
                        or p["phase"] != "WORKING"
                    ):
                        p["pending"] = True
                        log(t, s, "EXIT_PENDING", remaining=p["qty"], phase=p["phase"])
                        incident(t, s, "EXIT_INCOMPLETE_AT_CUTOFF")
            if positions.keys() <= marks.keys():
                eq = value()
                peak = max(peak, eq)
                pause = strategy.entry_pause(eq, prior, peak, latched)
                latched |= pause == "DRAWDOWN_REAUTHORIZATION_REQUIRED"
                daily_pause |= bool(pause)
                max_dd = max(max_dd, 1 - eq / peak)
        for s, p in positions.items():
            if s not in day.closingMarks or day.closingMarks[s] <= 0:
                raise ValueError("CLOSE_MARK_UNKNOWN")
        marks.update(day.closingMarks)
        prior = value()
        peak = max(peak, prior)
        max_dd = max(max_dd, 1 - prior / peak)
        latched |= prior <= peak * D(".92")
        curve.append(
            dict(
                session=d.isoformat(),
                equity=str(prior),
                settledCash=str(cash),
                unsettledProceeds=str(sum(n for _, n in unsettled)),
                openPositions=len(positions),
                positionLedger={
                    s: dict(
                        owned=p["qty"],
                        stop=str(p["stop"]),
                        target=str(p["target"]),
                        protectedQty=sum(lot["qty"] for lot in p["lots"] if lot["active"])
                        if p["phase"] == "WORKING"
                        else None,
                        status="EXIT_PENDING" if p["pending"] else p["phase"],
                        protectionOrders=brackets[s].protection_orders()
                        if bracket_mode
                        else [
                            dict(
                                execution=lot["execution"],
                                qty=lot["qty"],
                                active=lot["active"],
                                state=lot["attach"],
                            )
                            for lot in p["lots"]
                        ],
                    )
                    for s, p in positions.items()
                },
                drawdownLatched=latched,
            )
        )
        if (
            day.spyTotalReturn is None
            or day.matchedPassiveReturn is None
            or not day.benchmarkSourceRef
        ):
            full_benchmarks = False
        elif full_benchmarks:
            spy_value *= 1 + day.spyTotalReturn
            matched_value *= 1 + day.matchedPassiveReturn
            curve[-1].update(
                spyTotalReturnEquity=str(spy_value), matchedPassiveEquity=str(matched_value)
            )
    gains = sum(max(D(0), D(r["netUsd"])) for r in trades)
    losses = sum(max(D(0), -D(r["netUsd"])) for r in trades)
    profile = study.executionProfile or strategy.EXECUTION_PROFILE
    inputs = study.model_dump(mode="json")
    if not bracket_mode:
        del inputs["executionProfile"]
    for day_input in inputs["days"]:
        if not day_input["haltedAssets"]:
            del day_input["haltedAssets"]
        if not day_input["lostEntryAcks"]:
            del day_input["lostEntryAcks"]
    return dict(
        strategyId=strategy.ID,
        version=strategy.VERSION,
        kind="MODELED_PORTFOLIO_REPLAY",
        executionProfile=profile,
        inputDigest=digest([profile, inputs]),
        status="RESEARCH_ONLY",
        plans=plans,
        events=events,
        incidents=incidents,
        newExposureFrozen=frozen,
        trades=trades,
        equityCurve=curve,
        maxDrawdown=str(max_dd),
        netPortfolioReturn=str(prior / study.startingCash - 1),
        benchmarks=dict(
            spyTotalReturn=str(spy_value / study.startingCash - 1) if full_benchmarks else None,
            matchedPassiveReturn=str(matched_value / study.startingCash - 1)
            if full_benchmarks
            else None,
        ),
        netExpectancyR=str(sum(D(r["netR"]) for r in trades) / len(trades)) if trades else None,
        profitFactor=str(gains / losses) if losses else None,
    )
