"""AR-002/004: a consent-bound commissioning boundary, never a rolling reset."""

import json
from datetime import timedelta
from decimal import Decimal as D

from sqlalchemy import text

from app.brokers.alpaca_paper import stamp
from app.research.alt_mom import ET
from app.research.decisions import digest
from app.services import auto_ranked_pilot as pilot
from app.services.pilot_cost_ledger import reconcile

VERSION = "PILOT_RISK_EPOCH_V2"
TERMS = dict(
    version=VERSION,
    predecessor="PRESERVE_INCOMPLETE_UNKNOWN",
    effective="AUTHENTICATED_FLAT_BOOK_AFTER_COMMISSIONING",
    observations="ALL_REGULAR_SESSION_MINUTES_FROM_EFFECTIVE_TIME",
    accounting="RECONCILED_PAPER_LEDGER",
    commissioningReserveUsd="0.06",
    tradeReserve="FULL_UNDERWRITTEN_FEE_BOUND_USD_PER_TRADE_UNTIL_FINAL",
    unresolvedCosts="BLOCK_IF_POSTED_OVER_RESERVE_OR_COSTS_CAN_REACH_DAILY_CUTOFF",
    provisional="GROSS_MINUS_POSTED_COSTS_MINUS_FULL_UNFINALIZED_RESERVE",
    finalNet="ONLY_ON_EXECUTION_SPECIFIC_COST_EVIDENCE",
    lossHistory="CARRY_KNOWN_LOSSES_PEAK_AND_LATCHES",
    renewal="REUSE_SAME_BASELINE_NEVER_RESET",
)


async def load(db, scope, desk, native):
    row = (
        await db.execute(
            text("""select ref,baseline from pilot_risk_epochs
        where scope=:s and desk=:d and native=:n"""),
            dict(s=scope, d=desk, n=native),
        )
    ).one_or_none()
    from app.services.protected_commissioning import EPOCH

    if row and (
        digest(row.baseline) != row.ref or row.baseline["riskEpoch"] not in (VERSION, EPOCH)
    ):
        raise ValueError("FORWARD_BASELINE_CHANGED")
    return row.baseline if row else None


async def tie_posted_spy_cost(db, b, consent, snap):
    """An extra cash receipt for a terminal monitor read that excluded posted costs."""
    row = await pilot.terminal_row(db, b["scope"], b["desk"], b["account"])
    flat = row[-1]
    if flat.get("state") != "FLAT" or flat.get("cashTied") is True:
        return
    from app.brokers.alpaca_paper import check_identity
    from app.brokers.mechanical_reader import ReceiptReader

    r = ReceiptReader()
    try:
        check_identity(await r("/account"), b["account"])
        parent = await r.parent(row[2]["client"])
        direct = [await r.order(i) for i in flat["checkedChildren"]]
        old = await r.order(flat["targetReprice"]["old"]) if "targetReprice" in flat else None
        check_identity(await r("/account"), b["account"])
    finally:
        await r.close()
    pilot.verify_native(row, parent, direct, old)
    original = await db.scalar(
        text("select baseline from standing_sleeves where native=:n"), dict(n=b["account"])
    )
    lot = dict(
        id=row[0],
        orders=[flat["parent"], *flat["checkedChildren"]],
        executions=flat["executions"],
        symbol="SPY",
        gross=flat["gross"],
        bound=TERMS["commissioningReserveUsd"],
    )
    proof = reconcile(original, snap, [lot])
    if D(snap["bookedCash"]) != D(flat["bookedCash"]):
        raise ValueError("SPY_TERMINAL_POSTED_CASH_CHANGED")
    pilot.spy_chain(*row, posted=D(proof["trades"][row[0]]["postedUsd"]))
    await db.execute(
        text("""insert into pilot_cash_ties(consent,observation,ref,body)
        values(:c,:o,:r,cast(:b as jsonb)) on conflict do nothing"""),
        dict(c=consent, o=digest(flat), r=digest(proof), b=json.dumps(proof)),
    )


async def establish(db, b, ref, snap, now):
    from app.services import standing_sleeve as sleeve

    scope, desk, n = b["scope"], b["desk"], b["account"]
    from app.services.protected_commissioning import EPOCH
    from app.services.protected_commissioning import VERSION as ADMIT

    legacy = b.get("legacyCommissioning")
    term = TERMS | dict(version=EPOCH, effective=ADMIT) if legacy else TERMS
    if b.get("riskEpochTerms") != term or b.get("ownerConsent") != "MAC_OWNER_AUTO_PAPER_V1":
        raise ValueError("EXPLICIT_FORWARD_EPOCH_REQUIRED")
    existing = await load(db, scope, desk, n)
    if existing and (
        existing["riskEpoch"] != term["version"] or existing.get("legacyCommissioning") != legacy
    ):
        raise ValueError("EXISTING_EPOCH_NOT_COMPATIBLE")
    if existing:
        return  # pause, stop and a new release do not move the epoch
    kw = dict(s=scope, d=desk, n=n)
    original = await db.scalar(
        text("""select baseline from standing_sleeves where scope=:s
        and desk=:d and native=:n"""),
        kw,
    )
    if not original or D(original["allocation"]) != 25000:
        raise ValueError("ORIGINAL_SLEEVE_REQUIRED")
    # This transition supports exactly the commissioning sleeve (never a way
    # to omit prior trading history or to migrate an ambiguous commitment).
    if await db.scalar(
        text("""select exists(select from momentum_run_positions p join accounts a
        on a.id=p.account_id where a.broker_account_ref=:n
        union all select from reservations r join accounts a on a.id=r.account_id
        where a.broker_account_ref=:n and r.status='ACTIVE'
        union all select from external_action_slots where native=:n
        union all select from paper_validation_tickets t join accounts a on a.id=t.desk
        where a.broker_account_ref=:n and t.id<>:ticket and
        (t.client_id is not null or not t.revoked and t.expires>:now))"""),
        kw | dict(ticket=b["historicalReservation"]["ticket"], now=now),
    ):
        raise ValueError("EPOCH_PREDECESSOR_COMMITMENT_UNRESOLVED")
    row = None if legacy else await pilot.terminal(db, scope, desk, n)
    await pilot.admission(
        db,
        scope,
        desk,
        n,
        now,
        b["pilotLimits"],
        snap=snap,
        hold=b["historicalReservation"],
        legacy=legacy,
    )
    flat = snap["legacyLot"] if legacy else row[-1]
    spy_lot = (
        flat
        if legacy
        else dict(
            id=row[0],
            symbol="SPY",
            orders=[flat["parent"], *flat["checkedChildren"]],
            executions=flat["executions"],
            gross=flat["gross"],
            bound=TERMS["commissioningReserveUsd"],
        )
    )
    ledger = snap["v2Ledger"] if legacy else reconcile(original, snap, [spy_lot])
    fees = ledger["trades"][spy_lot["id"]]
    sell = (
        None
        if legacy and flat["owned"]
        else next(
            f for f in snap["activities"] if f["id"] in flat["executions"] and f["side"] == "sell"
        )
    )
    if (
        not now - timedelta(seconds=5) <= snap["start"] <= snap["at"] <= now
        or not legacy
        and snap["externalAssets"] != original["externalAssets"]
    ):
        raise ValueError("FORWARD_EPOCH_BOOK_OR_COST_MISMATCH")
    day = now.astimezone(ET).date()
    unsettled = sum(
        (
            D(f["qty"]) * D(f["price"])
            for f in snap["activities"]
            if f["activity_type"] == "FILL"
            and f["side"] == "sell"
            and stamp(f["transaction_time"]).astimezone(ET).date() == day
        ),
        D(0),
    )
    if min(D(snap["availableCash"]), D(snap["bookedCash"])) - unsettled < (
        D(original["allocation"]) + D(b["historicalReservation"]["cashHoldUsd"])
    ):
        raise ValueError("FORWARD_EPOCH_SETTLED_CAPACITY_REQUIRED")
    if (
        sell
        and stamp(sell["transaction_time"]).astimezone(ET).date() == day
        and D(fees["provisionalNetUsd"]) <= -D(b["pilotLimits"]["dailyRealizedLossUsd"])
    ):
        raise ValueError("AUTO_PAPER_DAILY_LOSS_CUTOFF")
    hist = (
        await db.scalars(
            text("""select body from momentum_risk_reads where
        scope=:series and account_id=:d"""),
            dict(series=scope + ":standing-minutes", d=desk),
        )
    ).all()
    # Only value observations that exist. Their extrema are lower bounds on
    # historical risk; never represent this result as a complete replay.
    lot = dict(
        asset=legacy["asset"] if legacy else row[1]["asset"],
        symbol="SPY",
        owned=D(flat["owned"]) if legacy else D(0),
        ids=spy_lot["orders"],
        executions=flat["executions"],
        gross=flat["gross"],
        fee=str(D(fees["postedUsd"]) + D(fees["reserveUsd"])),
        costPending=True,
        feeRef=digest(ledger),
    )
    observed = sleeve.value_observed(
        original, [*hist, sleeve.raw_sample(snap, original, now)], snap, [lot]
    )
    peak = D(observed["peakEquity"])
    if observed["drawdownLatched"] or observed["dailyLossPaused"]:
        raise ValueError("PREDECESSOR_KNOWN_RISK_BREACH")
    marks = (
        await db.scalars(
            text("""select momentum_marks from risk_snapshots where
        scope=:series and funded_account_id=:d order by as_of_utc"""),
            dict(series=scope + ":standing-sleeve", d=desk),
        )
    ).all()
    for m in marks:
        peak = max(peak, D(m["peakEquity"]), D(m["equity"]))
        if (
            m["baselineRef"] != digest(original)
            or m["drawdownLatched"]
            or m["dailyLossPaused"]
            or D(m["equity"]) <= peak * D(".92")
            or D(m["equity"]) <= D(m["sessionStartEquity"]) * D(".98")
        ):
            raise ValueError("PREDECESSOR_RECORDED_RISK_BREACH")
    start = min(D(original["allocation"]), D(observed["equity"]))
    if start <= peak * D(".92"):
        raise ValueError("PREDECESSOR_KNOWN_RISK_BREACH")
    base = dict(
        riskEpoch=term["version"],
        native=n,
        consent=ref,
        historyStatus="INCOMPLETE_UNKNOWN",
        predecessor=digest(original),
        allocation=original["allocation"],
        openingEquity=str(start),
        carriedPeak=str(peak),
        carriedDayStart=observed["sessionStartEquity"],
        initialCash=snap["bookedCash"],
        accountEquity=snap["accountEquity"],
        at=snap["at"].isoformat(),
        externalAssets=original["externalAssets"],
        stopEpoch=b["generation"],
        terminal=digest(legacy) if legacy else pilot.receipt(row),
        fees=fees,
        commissioningLot=spy_lot,
        openingLedger=ledger,
        gross=flat["gross"],
        unsettledUsd=str(unsettled),
        saleSession=str(stamp(sell["transaction_time"]).astimezone(ET).date())
        if sell and not legacy
        else None,
        commissioningGrossProceedsUsd=str(D(sell["qty"]) * D(sell["price"]))
        if sell and not legacy
        else "0",
        hold=digest(b["historicalReservation"]),
        book=sleeve.swing.native_ref(snap),
        activities=digest(sorted((r["id"], digest(r)) for r in snap["activities"])),
        observedHistory=digest(sorted(digest(r) for r in hist)),
    )
    if legacy:
        if not flat["owned"]:
            raise ValueError("PROTECTED_LEGACY_OPEN_AT_INCEPTION_REQUIRED")
        base.update(
            legacyCommissioning=legacy,
            openingLegacyMark=flat["mark"],
            openingLegacyCharge=snap["legacyCharge"],
            openingLegacyUnrealized=fees["unrealizedUsd"],
            # Replay the actual purchase once, starting from capital before
            # that purchase. Forward observations still begin at base.at.
            replayCapital=str(
                start - D(fees["unrealizedUsd"]) + D(fees["postedUsd"]) + D(fees["reserveUsd"])
            ),
        )
    if sleeve.expected(snap["at"], snap["at"]):
        seed = sleeve.raw_sample(snap, original, now)
        base["openingObservation"] = {k: v for k, v in seed.items() if k != "baselineRef"}
    await db.execute(
        text("""insert into pilot_risk_epochs(scope,desk,native,consent,ref,baseline)
        values(:s,:d,:n,:c,:r,cast(:b as jsonb))"""),
        kw | dict(c=ref, r=digest(base), b=json.dumps(base)),
    )
