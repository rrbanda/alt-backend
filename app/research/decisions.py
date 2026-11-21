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






def evaluate(packet: Packet) -> dict:
    with localcontext() as ctx:
        ctx.prec = 80
        if not isinstance(packet, Household):
            raise ValueError("TRADING_REPLAY_RETIRED")
        result = household(packet)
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
