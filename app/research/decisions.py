"""AR-001/004/005/006. Frozen, read-only USD replay policies. No I/O or wall clock."""

from decimal import Decimal as D
from decimal import localcontext
from hashlib import sha256
from typing import Annotated, Literal

import rfc8785
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Amount = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,8})?$")]
Signed = Annotated[str, Field(pattern=r"^-?(0|[1-9][0-9]{0,15})(\.[0-9]{1,8})?$")]
Ref = Annotated[str, Field(min_length=1, max_length=128)]
Asset = Literal["EQUITY", "BOND", "CASH", "UNKNOWN"]


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Balance(Frozen):
    account: Ref
    asset: Asset
    value: Amount


class Household(Frozen):
    kind: Literal["HOUSEHOLD"]
    asOf: AwareDatetime
    snapshotRef: Ref
    mandateRef: Ref
    balances: list[Balance] = Field(min_length=1, max_length=2048)
    targets: dict[Literal["EQUITY", "BOND", "CASH"], Amount]
    fundingIra: Ref
    reservedCash: Amount
    # Eligible cent-denominated exchanges in the funding IRA.
    menu: dict[Literal["EQUITY", "BOND"], Ref]


class Bar(Frozen):
    opensAt: AwareDatetime
    closesAt: AwareDatetime
    high: Amount
    low: Amount
    close: Amount
    spyClose: Amount
    volume: int = Field(strict=True, ge=0, le=10**12)

    @model_validator(mode="after")
    def consistent(self):
        if not (
            0 < D(self.low) <= D(self.close) <= D(self.high)
            and D(self.spyClose) > 0
            and self.opensAt < self.closesAt
        ):
            raise ValueError("Invalid regular session bar")
        return self


class Estimate(Frozen):
    at: AwareDatetime
    value: Signed


class Book(Frozen):
    ref: Ref
    at: AwareDatetime
    equity: Amount
    settledUnreservedCash: Amount
    riskFraction: Amount
    householdEquity: Amount
    sectorCapFraction: Amount
    sectorHeld: Amount
    sectorBuyReserved: Amount
    roundTripFeeReserveUsd: Amount


class MarketEvent(Frozen):
    instrument: Ref
    asOf: AwareDatetime
    sourceRef: Ref
    releaseAt: AwareDatetime
    actual: Signed
    consensus: list[Estimate] = Field(max_length=128)
    priorSurprises: list[Estimate] = Field(max_length=128)
    bars: list[Bar] = Field(min_length=1, max_length=1024)
    marketCapAtRelease: Amount


class Trading(MarketEvent):
    kind: Literal["PEAD"]
    nextOpenAt: AwareDatetime
    nextCloseAt: AwareDatetime
    openingPrice: Amount
    ask: Amount
    quoteAt: AwareDatetime
    book: Book


Packet = Annotated[Household | Trading, Field(discriminator="kind")]
ENGINE = "replay-1"
POLICY = {
    "PEAD": dict(
        id="PEAD-reference-v1",
        confirmationSessions=3,
        smaSessions=50,
        atrSessions=14,
        atrMultiplier="2",
        maxGapFraction="0.02",
        tickUsd="0.01",
        maxObservationAgeSeconds=60,
        maxRiskFraction="0.0075",
        minPriceUsd="10",
        maxPriceUsd="10000",
        minAvgVolume=500000,
        minAvgDollarVolume="20000000",
        minMarketCapUsd="1000000000",
    ),
    "HOUSEHOLD": dict(
        id="HOUSEHOLD-reference-v1",
        objective="EXACT_TARGET",
        routing="IRA_CASH_ONLY",
        exchangeIncrementUsd="0.01",
        feesUsd="0",
    ),
}


def digest(obj):
    return sha256(rfc8785.dumps(obj)).hexdigest()


def text(n):
    return format(n.normalize() if n else D(0), "f")


def blocked(reason, **evidence):
    return dict(outcome="BLOCKED", reasons=[reason], evidence=evidence)


def household(p):
    classes = ("EQUITY", "BOND", "CASH")
    if set(p.targets) != set(classes) or sum(D(x) for x in p.targets.values()) != 1:
        return blocked("CONFIRMED_TARGETS_REQUIRED")
    if any(r.asset == "UNKNOWN" and D(r.value) > 0 for r in p.balances):
        return blocked(
            "UNCLASSIFIED_HOLDING",
            accounts=sorted(
                {r.account for r in p.balances if r.asset == "UNKNOWN" and D(r.value) > 0}
            ),
        )
    before = {k: sum((D(b.value) for b in p.balances if b.asset == k), D(0)) for k in classes}
    total = sum(before.values())
    cash = sum(
        (D(b.value) for b in p.balances if b.account == p.fundingIra and b.asset == "CASH"), D(0)
    )
    if total <= 0 or D(p.reservedCash) > cash:
        return blocked("INCOMPLETE_FUNDING_BOOK")
    after = before.copy()
    legs = []
    for k in ("EQUITY", "BOND"):
        delta = total * D(p.targets[k]) - before[k]
        if not delta:
            continue
        if (
            delta < 0
            or delta != delta.quantize(D(".01"))
            or k not in p.menu
            or len(set(p.menu.values())) != len(p.menu)
        ):
            return blocked("NO_FEASIBLE_CASH_ONLY_ROUTE", asset=k)
        if cash - D(p.reservedCash) < delta:
            return blocked("INSUFFICIENT_IRA_CASH", asset=k)
        cash -= delta
        after[k] += delta
        after["CASH"] -= delta
        legs.append(
            dict(
                account=p.fundingIra,
                fund=p.menu[k],
                asset=k,
                exchangeUsd=text(delta),
                afterUsd={a: text(v) for a, v in after.items()},
            )
        )
    return dict(
        outcome="SCENARIO" if legs else "KEEP",
        legs=legs,
        totalUsd=text(total),
        beforeUsd={k: text(v) for k, v in before.items()},
        afterUsd={k: text(v) for k, v in after.items()},
        fundingCashAfterUsd=text(cash),
        taxableSalesUsd="0",
    )


def setup(p: MarketEvent):
    policy = POLICY["PEAD"]
    bars = p.bars
    if any(a.closesAt >= b.opensAt for a, b in zip(bars, bars[1:])) or bars[-1].closesAt > p.asOf:
        return blocked("SESSION_SEQUENCE_INVALID")
    if p.releaseAt > p.asOf:
        return blocked("EARNINGS_NOT_YET_PUBLIC")
    estimates = [e for e in p.consensus if e.at < p.releaseAt]
    prior = [D(e.value) for e in p.priorSurprises if e.at < p.releaseAt]
    if (
        not estimates
        or len(prior) < 4
        or len({e.at for e in p.priorSurprises if e.at < p.releaseAt}) != len(prior)
    ):
        return blocked("EPS_VINTAGE_REQUIRED")
    est = max(estimates, key=lambda e: e.at)
    if len({e.value for e in estimates if e.at == est.at}) != 1:
        return blocked("AMBIGUOUS_CONSENSUS")
    variance = sum((v - sum(prior) / len(prior)) ** 2 for v in prior) / (len(prior) - 1)
    if not variance:
        return blocked("ZERO_PRIOR_VARIANCE")
    sue = (D(p.actual) - D(est.value)) / variance.sqrt()
    day0 = next((i for i, b in enumerate(bars) if b.opensAt > p.releaseAt), len(bars))
    if (
        len(bars) < policy["smaSessions"]
        or day0 < 1
        or len(bars) - day0 != policy["confirmationSessions"]
    ):
        return blocked("INCOMPLETE_CONFIRMATION_WINDOW")
    ref = D(bars[day0 - 1].close)
    close = D(bars[-1].close)
    sma = sum(D(b.close) for b in bars[-policy["smaSessions"] :]) / policy["smaSessions"]
    spy = D(bars[-1].spyClose) / D(bars[day0 - 1].spyClose) - 1
    vol = sum(b.volume for b in bars[-20:]) / D(20)
    dollar_vol = sum(D(b.close) * b.volume for b in bars[-20:]) / 20
    conditions = dict(
        earnings_surprise=sue > 0,
        day0_reaction=D(bars[day0].close) > ref,
        confirmation_closes=all(D(b.close) > ref for b in bars[day0:]),
        final_sma50=close > sma,
        relative_return=close / ref - 1 > spy,
    )
    evidence = dict(
        conditions=conditions,
        sue=text(sue),
        consensus=est.value,
        consensusAt=est.at.isoformat(),
        sma50=text(sma),
        referenceClose=text(ref),
        stockReturn=text(close / ref - 1),
        benchmarkReturn=text(spy),
        signalAt=bars[-1].closesAt.isoformat(),
    )
    if not all(conditions.values()):
        return blocked("SIGNAL_FAILED", **evidence)
    if not (
        D(policy["minPriceUsd"]) <= close <= D(policy["maxPriceUsd"])
        and vol >= policy["minAvgVolume"]
        and dollar_vol >= D(policy["minAvgDollarVolume"])
        and D(p.marketCapAtRelease) >= D(policy["minMarketCapUsd"])
    ):
        return blocked("UNIVERSE_FILTER", **evidence)
    ranges = [
        max(D(b.high) - D(b.low), abs(D(b.high) - D(a.close)), abs(D(b.low) - D(a.close)))
        for a, b in zip(bars, bars[1:])
    ]
    n = policy["atrSessions"]
    atr = sum(ranges[:n]) / n
    for tr in ranges[n:]:
        atr = (atr * (n - 1) + tr) / n
    return dict(outcome="SETUP_ONLY", evidence=evidence, atr14=atr)


def trading(p):
    policy = POLICY["PEAD"]
    market = setup(p)
    if market["outcome"] != "SETUP_ONLY":
        return market
    evidence = market["evidence"]
    atr = market["atr14"]
    bars = p.bars
    close = D(bars[-1].close)
    if not bars[-1].closesAt < p.nextOpenAt < p.nextCloseAt:
        return blocked("INVALID_ENTRY_WINDOW", **evidence)
    if p.asOf < p.nextOpenAt:
        return dict(outcome="SETUP_ONLY", evidence=evidence)
    if (
        not p.nextOpenAt <= p.quoteAt <= p.asOf
        or (p.asOf - p.quoteAt).total_seconds() > policy["maxObservationAgeSeconds"]
    ):
        return blocked("QUOTE_STALE_OR_UNAVAILABLE", **evidence)
    if (
        p.asOf >= p.nextCloseAt
        or not p.nextOpenAt <= p.book.at <= p.asOf
        or (p.asOf - p.book.at).total_seconds() > policy["maxObservationAgeSeconds"]
    ):
        return blocked("ENTRY_OR_BOOK_EXPIRED", **evidence)
    from decimal import ROUND_FLOOR

    bound = (close * (1 + D(policy["maxGapFraction"]))).quantize(
        D(policy["tickUsd"]), rounding=ROUND_FLOOR
    )
    stop = (close - D(policy["atrMultiplier"]) * atr).quantize(
        D(policy["tickUsd"]), rounding=ROUND_FLOOR
    )
    evidence.update(atr14=text(atr), entryLimit=text(bound), stop=text(stop))
    if not 0 < stop < min(D(p.openingPrice), D(p.ask)) or max(D(p.openingPrice), D(p.ask)) > bound:
        return blocked("ENTRY_OUTSIDE_BOUNDS", **evidence)
    b = p.book
    if not (
        0 < D(b.riskFraction) <= D(policy["maxRiskFraction"])
        and 0 < D(b.sectorCapFraction) <= 1
        and D(b.householdEquity) >= D(b.equity) > 0
    ):
        return blocked("INVALID_BOOK_LIMITS", **evidence)
    budget = D(b.equity) * D(b.riskFraction)
    capacity = max(
        D(0),
        D(b.householdEquity) * D(b.sectorCapFraction) - D(b.sectorHeld) - D(b.sectorBuyReserved),
    )
    fees = D(b.roundTripFeeReserveUsd)
    limits = dict(
        STOP_RISK=int(max(D(0), budget - fees) / (bound - stop)),
        SECTOR=int(capacity / bound),
        SETTLED_CASH=int(max(D(0), D(b.settledUnreservedCash) - fees) / bound),
    )
    units = min(limits.values())
    return dict(
        outcome="SIZED_SCENARIO" if units else "BLOCKED",
        units=units,
        binding=sorted(k for k, v in limits.items() if v == units),
        unitLimits=limits,
        plannedRiskUsd=text(units * (bound - stop)),
        notionalUsd=text(units * bound),
        riskBudgetUsd=text(budget),
        remainingSectorUsd=text(capacity),
        evidence=evidence,
    )


def evaluate(packet: Packet) -> dict:
    with localcontext() as ctx:
        ctx.prec = 80
        result = household(packet) if isinstance(packet, Household) else trading(packet)
    return dict(
        engineVersion=ENGINE,
        policyVersion=POLICY[packet.kind]["id"],
        policy=POLICY[packet.kind],
        policyDigest=digest(POLICY[packet.kind]),
        evidenceKind="USER_SUPPLIED_REPLAY",
        executionAuthority="NONE",
        inputDigest=digest(packet.model_dump(mode="json")),
        result=result,
    )
