"""AR-004: host cutover gate for a reconciled flat commissioning book after close."""

from decimal import Decimal as D

from sqlalchemy import select, text

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.research.decisions import digest
from app.services import free_paper
from app.services import standing_sleeve as sleeve


def closed_rows(base, scope, desk, native, records, snap):
    """Only persisted, canonical regular-session observations can prove coverage."""
    wanted = sleeve.expected(paper.stamp(base["at"]), snap["at"])
    seen = {}
    for ident, body in records:
        at = paper.stamp(body["at"])
        key = sleeve.minute(at)
        if (
            key in seen
            or key not in wanted
            or body["native"] != native
            or body["baselineRef"] != digest(base)
            or ident != sleeve.raw_id(scope, desk, native, base, at)
        ):
            raise ValueError("CONFLICTING_SESSION_MINUTE")
        seen[key] = body
    if seen.keys() != wanted:
        raise ValueError("INCOMPLETE_STANDING_SLEEVE_MINUTES")
    if sleeve.minute(snap["at"]) in wanted:
        raise ValueError("AFTER_CLOSE_OBSERVATION_REQUIRED")
    return list(seen.values())


async def closed_mark(db, desk, native, proof, snap, base, hold, now):
    scope = settings.gate_scope
    leg = base["legacyCommissioning"]
    lot = snap["legacyLot"]
    if (
        proof != digest(leg)
        or snap["native"] != native
        or snap["checkedHistoricalHold"] != digest(hold)
        or lot["id"] != leg["smoke"]
        or D(lot["owned"]) != 0
        or lot["working"]
        or snap["rankedOutstanding"]
        or snap["openOrderIds"]
        or base.get("openingObservation") is not None
        or await db.scalar(text("select exists(select from momentum_run_positions)"))
    ):
        raise ValueError("EXACT_FLAT_CUTOVER_REQUIRED")
    mandate = await db.scalar(
        select(sleeve.Mandate)
        .where(sleeve.Mandate.scope == scope + ":standing-free-v2")
        .order_by(sleeve.Mandate.revision.desc())
        .limit(1)
    )
    if (
        not mandate
        or mandate.confirmed_by != settings.OWNER_SUBJECT
        or mandate.desk_terms.get("instrumentTermsPolicy") != free_paper.VERSION
        or D(mandate.desk_terms["cashReserveUsd"]) != 0
    ):
        raise ValueError("SLEEVE_SECTORS_UNKNOWN")
    records = (
        await db.execute(
            select(sleeve.Raw.id, sleeve.Raw.body).where(
                sleeve.Raw.scope == scope + sleeve.minute_series(base),
                sleeve.Raw.account_id == desk,
            )
        )
    ).all()
    history = closed_rows(base, scope, desk, native, records, snap)
    current = sleeve.raw_sample(snap, base, now)
    fee = snap["v2Ledger"]["trades"][lot["id"]]
    lots = [
        dict(
            asset=lot["asset"],
            symbol="SPY",
            owned=D(0),
            ids=lot["orders"],
            executions=lot["executions"],
            gross=lot["gross"],
            fee=D(fee["postedUsd"]) + D(fee["reserveUsd"]),
            feeRef=digest(fee),
            costPending=True,
            carryBuy=leg["buyExecutions"],
        )
    ]
    past = sleeve.replay(base, history, snap, lots)
    mark = sleeve.value_observed(base, [*history, current], snap, lots)
    for v in (past, mark):
        if v["dailyLossPaused"] or v["drawdownLatched"]:
            raise ValueError("LATCHED_SLEEVE")
    mark["freeSleeveCash"] = str(D(mark["freeSleeveCash"]) - D(hold["cashHoldUsd"]))
    if D(mark["freeSleeveCash"]) <= 0 or D(snap["rankedRoom"]) <= 0:
        raise ValueError("NO_RANKED_CAPACITY")
    return dict(
        **mark,
        historyComplete=True,
        blockers=[],
        historyRef=digest(sorted(map(digest, history))),
        currentRef=digest(current),
        currentAt=current["at"],
    )
