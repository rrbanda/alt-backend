"""AR-002/003/004. Deterministic economics and reconciliation decisions for the DAY profile."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal as D, ROUND_FLOOR, localcontext
from uuid import UUID

from app.research.decisions import digest
from app.services.strategy_execution_policy import ProtectedEntry, size_limits
from app.services.timed_exit_review import reviewed_remainder

PROFILE = "ORB_RANGE_STOP_15M_V1"
STUDY_POLICY = dict(
    profile=PROFILE,
    selection="STRAT-003-ORB.iex-v2",
    feed="iex",
    entry="ORIGINAL_ASK_FLOOR_DAY_LIMIT",
    expiry="ORIGINAL_QUOTE_EXPIRY_CANCEL_RECONCILE",
    stop="OPENING_LOW_FLOOR_GTC_PER_CONFIRMED_FILL",
    exit="BASELINE_PLUS_15M_MARKET_DAY_VERIFIED_REMAINDER",
    costs="FEES_SPREAD_SLIPPAGE",
    capacity="SHARED_BOOK_WHOLE_SHARES",
    benchmark="SPY_TOTAL_RETURN",
    requiredLifecycle=[
        "PARTIAL_FILL",
        "UNFILLED_PARENT",
        "STOP_ELECTION",
        "CANCEL_FILL_RACE",
        "EXIT_RESIDUAL",
    ],
)


def num(v):
    n = D(v)
    if not n.is_finite() or n.adjusted() >= 20 or n.as_tuple().exponent < -18:
        raise ValueError("DAY_INVALID_FINANCIAL_INPUT")
    return n


def floor_price(value):
    n = num(value)
    if n <= 0:
        raise ValueError("DAY_INVALID_PRICE")
    return n.quantize(D(".01") if n >= 1 else D(".0001"), rounding=ROUND_FLOOR)


def terms(run, item, packet, asset, accepted, window):
    """Only for a validated finding; never extends the originating decision window."""
    from app.services.strategy_agent import VERSION

    if (
        packet["strategyVersion"] != VERSION
        or packet["runId"] != run.id
        or packet["signalId"] != digest([run.id, item["signalId"]])
        or packet["packetDigest"]
        != digest({k: v for k, v in packet.items() if k != "packetDigest"})
        or datetime.fromisoformat(packet["asOf"]) != datetime.fromisoformat(run.baseline["asOf"])
        or datetime.fromisoformat(packet["expiresAt"]) != datetime.fromisoformat(item["expiresAt"])
    ):
        raise ValueError("DAY_SIGNAL_BINDING_MISMATCH")
    return _terms(run, item, asset, accepted, window, packet["signalId"], packet["packetDigest"])


def rules_terms(run, item, asset, published, window):
    from hashlib import sha256
    from app.research.day_breakout import VERSION

    b = run.baseline
    snapshot = b["universeSnapshot"]
    key = f"{VERSION}:{snapshot['id']}:{item['symbol']}:{item['evidence']['barStart']}"
    if (
        b["strategyVersion"] != VERSION
        or b["selectionVersion"] != VERSION
        or item["signalId"] != sha256(key.encode()).hexdigest()
    ):
        raise ValueError("DAY_SIGNAL_BINDING_MISMATCH")
    return _terms(
        run,
        item,
        asset,
        published,
        window,
        item["signalId"],
        digest([VERSION, run.id, snapshot["id"], item]),
    )


def _terms(run, item, asset, accepted, window, sid, source):
    with localcontext() as ctx:
        ctx.prec = 90
        b = run.baseline
        at = datetime.fromisoformat(b["asOf"])
        decision = datetime.fromisoformat(b["baselineDecisionAt"])
        expiry = datetime.fromisoformat(item["expiresAt"])
        qt = datetime.fromisoformat(item["evidence"]["quoteAt"])
        op, close = window
        if (
            item["state"] != "CONFIRMED"
            or b["observationKind"] != "ON_DEMAND"
            or b["feed"] != "iex"
        ):
            raise ValueError("DAY_SIGNAL_BINDING_MISMATCH")
        if (
            not asset
            or item.get("instrumentId") != asset
            or str(UUID(asset)) != asset
            or b["universeSnapshot"]["assetIds"].get(item["symbol"]) != asset
        ):
            raise ValueError("DAY_NATIVE_ASSET_REQUIRED")
        exit_at = decision + timedelta(minutes=15)
        if not (
            op + timedelta(minutes=16) <= at <= decision <= accepted < expiry < exit_at < close
            and op <= qt <= at
            and expiry <= qt + timedelta(seconds=10)
        ):
            raise ValueError("DAY_HANDOFF_EXPIRED_OR_OUTSIDE_SESSION")
        entry = ProtectedEntry(
            floor_price(item["evidence"]["ask"]), floor_price(item["evidence"]["rangeLow"])
        )
        high = num(item["evidence"]["rangeHigh"])
        bid = num(item["evidence"]["bid"])
        if not entry.stop <= high < bid <= num(item["evidence"]["ask"]) or entry.limit <= high:
            raise ValueError("DAY_ENTRY_BOUNDS_INVALID")
        result = dict(
            profile=PROFILE,
            runId=run.id,
            signalId=sid,
            instrumentId=asset,
            symbol=item["symbol"],
            sourceDigest=source,
            limitUsd=format(entry.limit, "f"),
            stopUsd=format(entry.stop, "f"),
            riskPerShareUsd=format(entry.limit - entry.stop, "f"),
            entryExpiresAt=expiry.isoformat(),
            exitTargetAt=exit_at.isoformat(),
            sessionClose=close.isoformat(),
            protectionPolicy="POST_FILL_GTC_V1",
            expiryPolicy="CANCEL_UNFILLED_AND_RECONCILE",
            exitPolicy="VERIFIED_OWNED_REMAINDER_ONLY",
            executionAuthority="NONE",
        )
        return result | dict(termsDigest=digest(result))


@dataclass(frozen=True)
class Headroom:
    """All USD capacities are authoritative, after existing positions/commitments."""

    cash: D
    sector: D
    position: D
    risk: D
    heat: D
    max_order: D
    remaining_budget: D
    remaining_exposure: D
    remaining_orders: int
    fees: D


def size(candidate, h, now):
    if candidate["profile"] != PROFILE or candidate["termsDigest"] != digest(
        {k: v for k, v in candidate.items() if k != "termsDigest"}
    ):
        raise ValueError("DAY_TERMS_CHANGED")
    if now >= datetime.fromisoformat(candidate["entryExpiresAt"]):
        raise ValueError("DAY_SIGNAL_EXPIRED")
    if type(h.remaining_orders) is not int or h.remaining_orders <= 0:
        raise ValueError("DAY_COUNT_EXHAUSTED")
    with localcontext() as ctx:
        ctx.prec = 90
        fields = (
            h.cash,
            h.sector,
            h.position,
            h.risk,
            h.heat,
            h.max_order,
            h.remaining_budget,
            h.remaining_exposure,
            h.fees,
        )
        if any(not isinstance(v, D) or num(v) < 0 for v in fields) or h.fees <= 0:
            raise ValueError("DAY_HEADROOM_INVALID")
        entry = ProtectedEntry(D(candidate["limitUsd"]), D(candidate["stopUsd"]))
        caps = size_limits(
            entry,
            cash=min(h.cash, h.max_order, h.remaining_budget, h.remaining_exposure),
            sector=min(h.position, h.sector),
            risk=h.risk,
            fees=h.fees,
            heat=h.heat,
        )
        units = min(caps.values())
        if units < 1:
            raise ValueError("DAY_CAPACITY_EXHAUSTED")
        return dict(
            units=units,
            maxCostUsd=format(entry.limit * units + h.fees, "f"),
            plannedRiskIncludingFeesUsd=format((entry.limit - entry.stop) * units + h.fees, "f"),
        )


def lifecycle(
    *,
    candidate,
    now,
    parent,
    filled,
    owned,
    stops,
    open_sells,
    cancel_claims,
    parent_cancel_claimed,
    closing_sell_claimed,
    authority,
):
    """Advisory next transition; caller must durably claim and recheck before broker I/O."""
    if candidate.get("profile") != PROFILE or candidate.get("termsDigest") != digest(
        {k: v for k, v in candidate.items() if k != "termsDigest"}
    ):
        return ("FREEZE_TERMS_CHANGED", None)
    if closing_sell_claimed:
        return ("LOOKUP_CLOSING_SELL", None)
    if now >= datetime.fromisoformat(candidate["sessionClose"]):
        return ("RECONCILE_SESSION_ENDED", None)
    if parent not in {"filled", "canceled", "expired"}:
        if parent_cancel_claimed:
            return ("LOOKUP_PARENT_CANCEL", None)
        if parent not in {"new", "partially_filled"}:
            return ("RECONCILE_PARENT", None)
        if now >= datetime.fromisoformat(candidate["entryExpiresAt"]):
            return ("CANCEL_OWN_PARENT" if authority else "FREEZE_AUTHORITY_REQUIRED", None)
        return ("RECONCILE_AND_PROTECT_FILLS", None)
    if now < datetime.fromisoformat(candidate["exitTargetAt"]):
        return ("RECONCILE_AND_PROTECT_FILLS", None)
    if not authority:
        return ("FREEZE_AUTHORITY_REQUIRED", None)
    if any(not s[0] for s in stops) or len({s[0] for s in stops}) != len(stops):
        return ("FREEZE_STOP_ID_CONFLICT", None)
    from app.services.auction_plan import choose

    # Reuse the existing per-stop cancellation and independently verified remainder checks,
    # not its session-20 closing-auction transport.
    step = choose(
        parent_status=parent,
        filled=filled,
        owned=owned,
        stops=stops,
        open_sells=open_sells,
        cancel_claims=cancel_claims,
        close_claimed=False,
    )
    if step.action == "SUBMIT_CLS":
        return ("CLOSE_VERIFIED_REMAINDER", step.units)
    return (step.action, step.stop_id)
