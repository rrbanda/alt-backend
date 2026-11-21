"""AR-006: chronological, long-only SEC filing portfolio development replay.

One cash account. Feed events are timestamped quotes; an entry decision cannot fill
on the quote which produced it. Overnight gaps execute at the observed bid.
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal as D
from decimal import localcontext
from typing import Literal

from pydantic import AwareDatetime, Field

from app.research.decisions import Amount, Frozen, digest
from app.research.qualification_metrics import closed_trade_gates
from app.research.sec_universe import EXCLUDED_ACCESSIONS
from app.research.sec_yoy import ET, VERSION, Filing, comparison
from app.services.strategy_execution_policy import (
    ProtectedEntry,
    bounded_entry,
    decide_exit,
    size_limits,
    within_bounds,
)

POLICY = dict(
    id="SEC-YOY-costed-dev-v1",
    entryGap="0.02",
    atrPeriod=14,
    atrMultiple="2",
    holdSessions=20,
    lot="whole",
    entryTif="DAY",
    stopTif="GTC",
    sameClockPriority="CIK",
    volumeModel="displayed-depth",
    cashSettlement="T+1",
    executionAuthority="NONE",
)


class Daily(Frozen):
    session: date
    high: Amount
    low: Amount
    close: Amount


class Market(Frozen):
    filing: Filing
    memberFrom: date
    memberThrough: date
    mappingSource: str = Field(min_length=1)
    sector: str = Field(min_length=1)
    warmup: list[Daily] = Field(min_length=15, max_length=2000)
    openUsd: Amount
    riskFraction: Amount


class Quote(Frozen):
    cik: str
    at: AwareDatetime
    bid: Amount
    ask: Amount
    bidUnits: int = Field(ge=0)
    askUnits: int = Field(ge=0)
    event: Literal["QUOTE", "CLOSE"]


class Bundle(Frozen):
    kind: Literal["COSTED_SEC_PORTFOLIO_V1"]
    universeSource: str = Field(min_length=1)
    tapeSource: str = Field(min_length=1)
    initialCashUsd: Amount
    feePerOrderUsd: Amount
    slippagePerShareUsd: Amount
    sectorCap: Amount
    heatCap: Amount
    sessions: list[date] = Field(min_length=20, max_length=5000)
    closesAt: dict[date, AwareDatetime]
    markets: list[Market] = Field(min_length=1, max_length=4096)
    ticks: list[Quote] = Field(min_length=1, max_length=1000000)


def terms(m):
    w = m.warmup
    if any(x.session >= y.session for x, y in zip(w, w[1:])) or any(
        not 0 < D(x.low) <= D(x.close) <= D(x.high) for x in w
    ):
        raise ValueError("Invalid dated ATR history")
    tr = [
        max(D(x.high) - D(x.low), abs(D(x.high) - D(p.close)), abs(D(x.low) - D(p.close)))
        for p, x in zip(w, w[1:])
    ]
    atr = sum(tr[:14]) / 14
    for x in tr[14:]:
        atr = (13 * atr + x) / 14
    c = D(w[-1].close)
    entry=bounded_entry(c,atr,gap=D(POLICY["entryGap"]),multiple=D(POLICY["atrMultiple"]),tick=D(".01"))
    return entry.limit,entry.stop


def replay(data: Bundle):
    with localcontext() as ctx:
        ctx.prec = 80
        return _ledger(data)


def _ledger(data):
    days = data.sessions
    if days != sorted(set(days)) or any(d.weekday() > 4 for d in days):
        raise ValueError("Invalid exchange sessions")
    if set(data.closesAt) != set(days) or any(
        t.astimezone(ET).date() != d for d, t in data.closesAt.items()
    ):
        raise ValueError("Dated regular close required for each session")
    cap, heat, fee, slip = map(
        D, (data.sectorCap, data.heatCap, data.feePerOrderUsd, data.slippagePerShareUsd)
    )
    cash = D(data.initialCashUsd)
    if not 0 < cap <= 1 or not 0 < heat <= 1 or cash <= 0:
        raise ValueError("Invalid portfolio limits")
    candidates = {}
    for m in data.markets:
        f = m.filing
        if f.accession in EXCLUDED_ACCESSIONS:
            raise ValueError("Pilot accession in study")
        idx = next((i for i, d in enumerate(days) if d > f.filed), None)
        if (
            idx is None
            or idx == 0
            or idx + 19 >= len(days)
            or m.warmup[-1].session != days[idx - 1]
        ):
            raise ValueError("Incomplete warmup or forward horizon")
        if not m.memberFrom <= f.filed <= days[idx] <= m.memberThrough:
            raise ValueError("Missing historical membership")
        pair = comparison(f)
        if pair is None:
            raise ValueError("Incomparable EPS")
        if pair[0] <= pair[1]:
            continue
        key = (f.cik, days[idx])
        if key in candidates:
            raise ValueError("Ambiguous entry event")
        bound, stop = terms(m)
        if not 0 < stop < bound or not 0 < D(m.riskFraction) <= D(".0075"):
            raise ValueError("Invalid risk inputs")
        candidates[key] = (m, bound, stop, days[idx + 19])
    pending = {}
    positions = {}
    marks = {}
    decisions = set()
    trades = []
    unsettled = defaultdict(D)
    reasons = defaultdict(int)
    ticks = sorted(data.ticks, key=lambda q: (q.at, q.cik))
    if len({(q.at, q.cik) for q in ticks}) != len(ticks):
        raise ValueError("Ambiguous quote ordering")
    for q in ticks:
        day = q.at.astimezone(ET).date()
        if day not in days:
            raise ValueError("Quote outside calendar")
        local = q.at.astimezone(ET)
        if (
            local < local.replace(hour=9, minute=30, second=0, microsecond=0)
            or q.at > data.closesAt[day]
            or (q.event == "CLOSE") != (q.at == data.closesAt[day])
        ):
            raise ValueError("Quote outside declared regular session")
        bid, ask = D(q.bid), D(q.ask)
        if not 0 < bid <= ask:
            raise ValueError("Invalid spread")
        for d in list(unsettled):
            if d < day:
                cash += unsettled.pop(d)
        if any(day > o["day"] for o in pending.values()):
            raise ValueError("Unobserved DAY order expiry")
        marks[q.cik] = bid
        pos = positions.get(q.cik)
        if pos:
            if day > pos["exit"]:
                raise ValueError("Missing session-20 close")
            if bid <= pos["stop"]:
                pos["triggered"] = True
            # Simulation has one arbiter for the modeled stop / timed exit. At a
            # broker the outstanding independent sell quantity must be observed.
            exit_decision=decide_exit(owned=D(pos["units"]),other_sell_units=D(0),
                stop_triggered=pos["triggered"],session_number=days.index(day)-days.index(pos["day"])+1,
                at_close=q.event=="CLOSE",hold_sessions=POLICY["holdSessions"])
            if exit_decision.units:
                units = min(int(exit_decision.units), q.bidUnits)
                if units:
                    px = bid - slip
                    if px <= 0:
                        raise ValueError("Invalid exit price")
                    cost = fee if not pos["exitFee"] else D(0)
                    unsettled[day] += units * px - cost
                    pos["exitFee"] = True
                    pos["proceeds"] += units * px - cost
                    pos["units"] -= units
                    if not pos["units"]:
                        trades.append(
                            dict(
                                cik=q.cik,
                                entry=pos["day"].isoformat(),
                                exit=day.isoformat(),
                                reason=exit_decision.reason,
                                netPnlUsd=str(pos["proceeds"] - pos["basis"]),
                                initialRiskUsd=str(pos["risk"]),
                                feesUsd=str(fee * 2),
                            )
                        )
                        del positions[q.cik]
                continue
        order = pending.get(q.cik)
        if order and q.event == "CLOSE":
            del pending[q.cik]
            reasons["DAY_EXPIRED"] += 1
            continue
        if order and q.event != "CLOSE" and ask + slip <= order["bound"] and q.askUnits:
            # Conservative partials: book displayed quantity, cancel remaining entry.
            units = min(order["units"], q.askUnits)
            if bid <= order["stop"]:
                del pending[q.cik]
                reasons["STOP_ALREADY_BREACHED"] += 1
                continue
            basis = units * (ask + slip) + fee
            cash -= basis
            if cash < 0:
                raise ValueError("Negative settled cash")
            positions[q.cik] = dict(
                **(order | {"units": units}),
                basis=basis,
                proceeds=D(0),
                triggered=False,
                exitFee=False,
                risk=units * (order["bound"] - order["stop"]),
            )
            del pending[q.cik]
            if units < order["units"]:
                reasons["PARTIAL_ENTRY_REMAINDER_CANCELLED"] += 1
            continue
        key = q.cik, day
        if key in decisions or key not in candidates:
            continue
        decisions.add(key)
        m, bound, stop, exit_day = candidates[key]
        if (
            pos
            or q.event == "CLOSE"
            or not within_bounds(ProtectedEntry(bound,stop),D(m.openUsd),bid,ask)
        ):
            reasons["ENTRY_BLOCKED"] += 1
            continue
        equity = (
            cash
            + sum(unsettled.values())
            + sum(p["units"] * marks[s] for s, p in positions.items())
        )
        committed = list(pending.values()) + list(positions.values())
        available = cash - sum(o["units"] * o["bound"] + fee for o in pending.values())
        sector = (
            equity * cap
            - sum(o["units"] * o["bound"] for o in pending.values() if o["sector"] == m.sector)
            - sum(p["units"] * marks[s] for s, p in positions.items() if p["sector"] == m.sector)
        )
        room = equity * heat - sum(
            o["units"] * (o["bound"] - o["stop"]) + 2 * fee for o in committed
        )
        units=min(size_limits(ProtectedEntry(bound,stop),cash=available,sector=sector,
                              risk=equity*D(m.riskFraction),heat=room,fees=2*fee).values())
        if units < 1:
            reasons["CAPACITY"] += 1
            continue
        pending[q.cik] = dict(
            day=day, units=units, bound=bound, stop=stop, exit=exit_day, sector=m.sector
        )
    if any(
        not any(q.cik == sym and q.at == data.closesAt[o["day"]] for q in ticks)
        for sym, o in pending.items()
    ):
        raise ValueError("Missing end-of-day evidence for pending entry")
    if positions or decisions != set(candidates):
        raise ValueError("Missing decision or executable exit observation")
    reasons["DAY_EXPIRED"] += len(pending)
    final = cash + sum(unsettled.values())
    pnl = sum((D(x["netPnlUsd"]) for x in trades), D(0))
    if final - D(data.initialCashUsd) != pnl:
        raise ValueError("Portfolio ledger mismatch")
    return dict(
        policyDigest=digest(POLICY),
        events=len(data.markets),
        signals=len(candidates),
        trades=trades,
        endingEquityUsd=str(final),
        netPnlUsd=str(pnl),
        reasons=dict(reasons),
    )


def report(job, raw):
    from datetime import UTC, datetime
    from app.research.sec_yoy import check_research_window

    check_research_window(job.terms)

    data = Bundle.model_validate_json(raw)
    w = job.terms.get("registration")
    if w and (
        data.sessions[0] < date.fromisoformat(w["start"])
        or data.sessions[-1] > date.fromisoformat(w["end"])
        or any(
            not date.fromisoformat(w["start"]) <= m.filing.filed <= date.fromisoformat(w["end"])
            for m in data.markets
        )
    ):
        raise ValueError("Portfolio crosses preregistered window")
    ledger = replay(data)
    trades = ledger["trades"]
    phase = {
        "WALK_FORWARD": "VALIDATION",
        "DEVELOPMENT": "DEVELOPMENT",
        "LOCKED_HOLDOUT": "HOLDOUT",
    }[job.terms["window"]]
    minimum = 100 if phase == "DEVELOPMENT" else 30
    enough = len(trades) >= minimum
    pnl = D(ledger["netPnlUsd"])
    costs = sum(D(t["feesUsd"]) for t in trades)
    expectancy = (
        sum(D(t["netPnlUsd"]) / D(t["initialRiskUsd"]) for t in trades) / len(trades)
        if trades
        else None
    )
    result = dict(
        reportId=job.id,
        strategyVersion=VERSION,
        datasetDigest=job.terms["datasetDigest"],
        parameterDigest=digest(POLICY),
        trialRegistryId=job.registry_id,
        generatedAt=datetime.now(UTC).isoformat(),
        lockedHoldout=phase == "HOLDOUT",
        gates=closed_trade_gates(trades,phase),
        assignedStatus="RESEARCH_ONLY" if enough else "INSUFFICIENT_DATA",
        costAssumptions=[
            "Observed bid/ask, supplied adverse slippage and fee per order; cash settlement next session."
        ],
        warnings=["NO_PROMOTION_EVIDENCE", "TOTAL_RETURN_BENCHMARK_UNQUALIFIED"],
        benchmark="SPY",
        evidenceRefs=[job.terms["datasetDigest"]],
        dataSources=[data.universeSource, data.tapeSource],
        sensitivity=[],
        windows=[
            dict(
                kind=phase,
                start=data.sessions[0].isoformat(),
                end=data.sessions[-1].isoformat(),
                events=ledger["events"],
                signals=ledger["signals"],
                trades=len(trades),
                grossPnlUsd=str(pnl + costs) if enough else None,
                netPnlUsd=str(pnl) if enough else None,
                netExpectancyR=format(expectancy.quantize(D("1e-18")), "f") if enough else None,
                confidenceInterval95R=None,
            )
        ],
    )
    return ledger, result
