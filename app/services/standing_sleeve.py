"""AR-004: replay the original standing sleeve, using only observed account minutes.

The append-only observation store is independent of grants and of ordinary risk
snapshots. Capturing a minute requires no strategy or mechanical authorization.
"""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal as D

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import async_session_factory
from app.models.mandate import Mandate
from app.models.momentum_risk import MomentumRiskRead as Raw
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.momentum_worker import MomentumWrite
from app.models.risk import RiskSnapshot
from app.research import alt_mom as m
from app.research import entry_timing as timing
from app.research.decisions import digest
from app.services import auto_ranked_pilot as pilot
from app.services import free_paper
from app.services import standing_grant as grant
from app.services import standing_swing as swing
from app.services import strategy_catalog as catalog
from app.services.momentum_pnl import settlement
from app.services.sleeve_reservations import reservation_breakdown
from app.services.validation_book import account_sample

MIN = timedelta(minutes=1)


def minute(at):
    return at.astimezone(UTC).replace(second=0, microsecond=0)


def expected(began, until):
    result = set()
    first = began.astimezone(m.ET).date()
    last = until.astimezone(m.ET).date()
    for day, close in m.schedule(first, last).items():
        if first <= day <= last:
            start = max(minute(began), datetime.combine(day, time(9, 30), m.ET).astimezone(UTC))
            while start < close and start <= until:
                result.add(start)
                start += MIN
    return result


def raw_sample(snap, base, now):
    at = snap["at"]
    if (
        snap["reconciled"] is not True
        or not now - timedelta(seconds=5) <= snap["start"] <= at <= now
        or minute(at) != minute(snap["start"])
        or at < paper.stamp(base["at"])
    ):
        raise ValueError("SLEEVE_MINUTE_SAMPLE_STALE")
    return dict(
        baselineRef=digest(base),
        native=snap["native"],
        at=at.isoformat(),
        holdings={
            p["asset_id"]: [p["symbol"], str(p["qty"]), str(p["market_value"])]
            for p in snap["positions"]
        },
        bookRef=swing.native_ref(snap),
        activityRef=digest(sorted([r["id"], digest(r)] for r in snap["activities"])),
    )


def raw_id(scope, desk, native, base, at):
    return digest(["STANDING_MINUTE_V1", scope, desk, native, digest(base), minute(at).isoformat()])


async def baseline(db, desk, native):
    if settings.PAPER_RANKED_PILOT_WORKER:
        from app.services.pilot_risk_epoch import load

        epoch = await load(db, settings.gate_scope, desk, native)
        if epoch is not None:
            return epoch
    base = await db.scalar(
        text("""select baseline from standing_sleeves
            where scope=:s and desk=:d and native=:n"""),
        dict(s=settings.gate_scope, d=desk, n=native),
    )
    if not base or D(base["allocation"]) != 25000:
        raise ValueError("ORIGINAL_SLEEVE_REQUIRED")
    return base


async def capture(
    desk,
    native,
    *,
    sessions=async_session_factory,
    clock=lambda: datetime.now(UTC),
    sample=account_sample,
):
    swing.worker_binding(native)
    scope = settings.gate_scope
    now = clock()
    loc = now.astimezone(m.ET)
    close = m.schedule(loc.date(), loc.date()).get(loc.date())
    if not close or not datetime.combine(loc.date(), time(9, 30), m.ET) <= now < close:
        return None
    async with sessions() as db:
        base = await baseline(db, desk, native)
        ident = raw_id(scope, desk, native, base, now)
        if await db.get(Raw, ident) and not timing.possible(now):
            return None
    snap = await sample(native)
    if snap["native"] != native:
        raise ValueError("SLEEVE_MINUTE_BINDING_CHANGED")
    body = raw_sample(snap, base, clock())
    if minute(snap["at"]) != minute(now):
        raise ValueError("SLEEVE_MINUTE_ROLLED")
    async with sessions.begin() as db:
        await db.execute(
            insert(Raw)
            .values(id=ident, scope=scope + minute_series(base), account_id=desk, body=body)
            .on_conflict_do_nothing()
        )
    return snap


def executions(snap, lot, began):
    """Reconcile every journaled execution ID/hash against the independent activity page."""
    receipts = lot["executions"]
    found = []
    for r in snap["activities"]:
        if r["activity_type"] != "FILL" or r["id"] not in receipts:
            continue
        at = paper.stamp(r["transaction_time"])
        side = r["side"]
        qty, px = D(r["qty"]), D(r["price"])
        if (
            not (
                began <= at <= snap["at"]
                or at < began
                and lot.get("carryBuy", {}).get(r["id"]) == receipts[r["id"]]
                and side == "buy"
            )
            or side not in {"buy", "sell"}
            or qty <= 0
            or qty != int(qty)
            or px <= 0
            or r["symbol"] != lot["symbol"]
            or r["order_id"] not in lot["ids"]
            or digest([r["order_id"], str(r["qty"]), str(r["price"]), r["transaction_time"]])
            != receipts[r["id"]]
        ):
            raise ValueError("SLEEVE_EXECUTION_CONFLICT")
        found.append((at, r["id"], qty if side == "buy" else -qty, px))
    if len(found) != len(receipts) or not found:
        raise ValueError("SLEEVE_EXECUTION_MISSING")
    return sorted(found)


def replay(base, history, snap, lots):
    """Revalue native inventory at each known minute. Fees must be statement-backed.

    Until the final execution, an aggregate statement does not date individual
    fee debits: use gross for the peak and net of the *entire* fee for downside.
    """
    began = paper.stamp(base["at"])
    now = snap["at"]
    if set(minute(paper.stamp(r["at"])) for r in history) != expected(began, now):
        raise ValueError("INCOMPLETE_STANDING_SLEEVE_MINUTES")
    return value_observed(base, history, snap, lots)


def minute_series(base):
    if "legacyCommissioning" in base:
        return ":protected-legacy-minutes"
    return (
        ":forward-minutes"
        if base.get("riskEpoch") == "PILOT_RISK_EPOCH_V2"
        else ":standing-minutes"
    )


def value_observed(base, history, snap, lots):
    """Value supplied observations; only replay() can certify complete coverage."""
    began, now = paper.stamp(base["at"]), snap["at"]
    rows = sorted(history, key=lambda r: paper.stamp(r["at"]))
    used = set()
    symbols = set()
    for lot in lots:
        ids = set(lot["executions"])
        if used & ids or lot["asset"] in base["externalAssets"] or lot["symbol"] == "AMZN":
            raise ValueError("AMBIGUOUS_SLEEVE_OWNERSHIP")
        used.update(ids)
        symbols.add(lot["symbol"])
        lot["events"] = executions(snap, lot, began)
        balance = D(0)
        for _, _, n, _ in lot["events"]:
            balance += n
            if balance < 0:
                raise ValueError("SLEEVE_SHORT_OR_AMBIGUOUS_EXECUTION")
        gross = -sum(n * px for _, _, n, px in lot["events"])
        if (
            balance != lot["owned"]
            or (not balance and gross != D(lot["gross"]))
            or not lot["feeRef"]
            or not D(lot["fee"]).is_finite()
            or D(lot["fee"]) < 0
        ):
            raise ValueError("SLEEVE_CASHFLOW_OR_FEE_CONFLICT")
    for r in snap["activities"]:
        if r.get("symbol") not in symbols:
            continue
        if r["activity_type"] == "FILL":
            if paper.stamp(r["transaction_time"]) >= began and r["id"] not in used:
                raise ValueError("FOREIGN_EXECUTION_IN_SLEEVE_ASSET")
        elif r["activity_type"] not in {"FEE", "FEE_TAF", "FEE_REG"} and r.get(
            "date", "9999"
        ) >= str(began.date()):
            raise ValueError("UNATTRIBUTED_SLEEVE_ACTIVITY")
    opening = D(base.get("openingEquity", base["allocation"]))
    last_hi = opening
    peak = D(base.get("carriedPeak", base["allocation"]))
    start = D(base.get("carriedDayStart", opening))
    cash = opening
    day = began.astimezone(m.ET).date() if "riskEpoch" in base else None
    daily = latched = False
    for r in rows:
        at = paper.stamp(r["at"])
        if (
            r["baselineRef"] != digest(base)
            or r["native"] != snap["native"]
            or not began <= at <= now
        ):
            raise ValueError("SLEEVE_MINUTE_LINEAGE_CHANGED")
        current = at.astimezone(m.ET).date()
        if day != current:
            start = last_hi
            daily = False
            day = current
        cash = D(base.get("replayCapital", opening))
        fee_uncertain = D(0)
        quantities = {}
        for lot in lots:
            fills = [e for e in lot["events"] if e[0] <= at]
            if not fills:
                continue
            n = sum(e[2] for e in fills)
            cash -= sum(e[2] * e[3] for e in fills) + D(lot["fee"])
            if n or lot.get("costPending"):
                fee_uncertain += D(lot["fee"])
            asset = lot["asset"]
            quantities[asset] = quantities.get(asset, D(0)) + n
        equity = cash
        if legacy := base.get("legacyCommissioning"):
            ext = legacy["externalAsset"]
            outside = r["holdings"].get(ext)
            if (
                not outside
                or outside[0] != "AMZN"
                or D(outside[1]) != 74
                or set(r["holdings"]) - {ext} != {asset for asset, n in quantities.items() if n}
            ):
                raise ValueError("HISTORICAL_PARTITION_NOT_RECONCILED")
        for asset, n in quantities.items():
            pos = r["holdings"].get(asset)
            if n != (D(pos[1]) if pos else 0):
                raise ValueError("HISTORICAL_SLEEVE_HOLDINGS_MISMATCH")
            if n:
                if D(pos[2]) <= 0:
                    raise ValueError("HISTORICAL_SLEEVE_VALUE_UNKNOWN")
                equity += D(pos[2])
        last_hi = equity + fee_uncertain
        peak = max(peak, last_hi)
        daily |= equity <= start * D(".98")
        latched |= equity <= peak * D(".92")
    # Today's sale proceeds are not spendable. This is only an extra hold,
    # not a certification of the broker account's cash settlement.
    unsettled = sum(
        (
            -n * px
            for lot in lots
            for at, _, n, px in lot["events"]
            if n < 0 and at.astimezone(m.ET).date() == now.astimezone(m.ET).date()
        ),
        D(0),
    )
    if base.get("saleSession") == str(now.astimezone(m.ET).date()):
        unsettled += D(base["commissioningGrossProceedsUsd"])
    return dict(
        equity=str(equity),
        sessionStartEquity=str(start),
        peakEquity=str(peak),
        freeSleeveCash=str(cash - unsettled),
        dailyLossPaused=daily,
        drawdownLatched=latched,
    )


def no_fill_lot(pair, snap):
    """Only a positively identified, terminal zero-fill releases original capacity."""
    b, terms = pair["body"], pair["terms"]
    pr = b.get("brokerProof") or {}
    orders = pr.get("orders", [])
    ids = {r["role"]: r["native"] for r in orders}
    if (
        b["state"] != "NO_FILL"
        or digest(terms) != pair["ticket"]
        or terms["order"]["symbol"] != "AAPL"
        or terms.get("native") != snap["native"]
        or pair["client_id"] != "pv-" + pair["ticket"][:40]
        or pr.get("source") != "ALPACA_REST_ACTIVITY_V1"
        or pr.get("account") != snap["native"]
        or pr.get("ticket") != pair["ticket"]
        or pr.get("grant") != terms["activation"]
        or pr.get("client") != pair["client_id"]
        or set(ids) != {"entry", "target", "stop"}
        or len(orders) != len(set(ids.values()))
        or len(orders) != 3
        or ids["entry"] != pr["parent"]
        or [ids["target"], ids["stop"]] != pr["originalChildren"]
        or sorted(ids.values()) != sorted(b["nativeIds"])
        or any(
            r["state"] not in {"canceled", "expired", "rejected"}
            or D(r["filled"]) != 0
            or D(r["qty"]) != 1
            or r["side"] != ("buy" if r["role"] == "entry" else "sell")
            or (r["role"] == "entry" and r["client"] != pair["client_id"])
            for r in orders
        )
        or pr["openIds"]
        or D(b["owned"])
        or b["executions"] != {}
        or any(
            f.get("symbol") == "AAPL"
            and (
                f.get("activity_type") != "FILL"
                or paper.stamp(f["transaction_time"]) >= paper.stamp(terms["order"]["validFrom"])
            )
            for f in snap["activities"]
        )
    ):
        raise ValueError("AAPL_UNKNOWN_RESERVES_POSITION_SLOT")


async def original_lots(db, desk, native, snap, base, free, isolated):
    scope = settings.gate_scope
    pair = (
        (
            await db.execute(
                text("""select t.terms,t.client_id,p.ticket,s.body from standing_probes p
        join paper_validation_tickets t on p.ticket=t.id
        join standing_probe_samples s on s.ticket=t.id
        where p.native=:n and t.scope=:s and t.desk=:d order by seq desc limit 1"""),
                dict(n=native, s=scope, d=desk),
            )
        )
        .mappings()
        .one()
    )
    b = pair["body"]
    pending = free and b["state"] == "FLAT_FEES_PENDING"
    no_fill = isolated and b["state"] == "NO_FILL"
    if no_fill:
        no_fill_lot(pair, snap)
    elif b["state"] != "CLOSED_RECONCILED" and not pending:
        raise ValueError("MECHANICAL_FINAL_COSTS_REQUIRED")
    elif isolated:
        # Real economic history still belongs to the original sleeve. Do not
        # accept weaker fee/protection evidence just because the grant changed.
        await grant.require_validation(db, scope, desk, native, free=free)
    order = pair["terms"]["order"]
    return (
        []
        if no_fill
        else [
            dict(
                asset=order["asset"],
                symbol=order["symbol"],
                owned=D(0),
                ids=b["nativeIds"],
                executions=b["executions"],
                gross=b["grossUsd"],
                fee=free_paper.conservative_cost(snap, base, order["feeBound"])
                if pending
                else b["feesUsd"],
                feeRef=free_paper.VERSION if pending else b["feeEvidenceRef"],
                costPending=pending,
            )
        ]
    )


async def portfolio(db, desk, native, proof, snap, base, *, free=False, isolated=False, hold=None):
    scope = settings.gate_scope
    if hold is None:
        lots = await original_lots(db, desk, native, snap, base, free, isolated)
    else:
        if not isolated or not free or snap.get("checkedHistoricalHold") != digest(hold):
            raise ValueError("HISTORICAL_RESERVATION_BINDING_CHANGED")
        legacy = base.get("legacyCommissioning")
        row = None if legacy else await pilot.terminal(db, scope, desk, native)
        if proof != (
            digest(legacy) if legacy else pilot.receipt(row)
        ) or hold != await pilot.original_hold(db, scope, desk, native):
            raise ValueError("PILOT_PROOF_CHANGED")
        # Replay actual smoke executions, not a fictitious AAPL zero-fill lot.
        # Account fees are a conservative downside hold, never final net P&L.
        flat = None if legacy else row[-1]
        lots = (
            []
            if "riskEpoch" in base
            else [
                dict(
                    asset=row[1]["asset"],
                    symbol="SPY",
                    owned=D(0),
                    ids=[flat["parent"], *flat["checkedChildren"]],
                    executions=flat["executions"],
                    gross=flat["gross"],
                    fee=free_paper.conservative_cost(snap, base, "0"),
                    feeRef=proof,
                    costPending=True,
                )
            ]
        )
        if legacy:
            l = snap["legacyLot"]  # noqa: E741
            f = snap["v2Ledger"]["trades"][l["id"]]
            lots = [
                dict(
                    asset=l["asset"],
                    symbol="SPY",
                    owned=D(l["owned"]),
                    ids=l["orders"],
                    executions=l["executions"],
                    gross=l["gross"],
                    fee=D(f["postedUsd"]) + D(f["reserveUsd"]),
                    feeRef=digest(f),
                    costPending=True,
                    carryBuy=legacy["buyExecutions"],
                )
            ]
    md = await db.scalar(
        select(Mandate)
        .where(Mandate.scope == scope + (":standing-free-v2" if free else ":standing-sleeve"))
        .order_by(Mandate.revision.desc())
        .limit(1)
    )
    if (
        not md
        or md.confirmed_by != settings.OWNER_SUBJECT
        or md.desk_terms.get("instrumentTermsPolicy")
        != (free_paper.VERSION if free else grant.DESK_TERMS["instrumentTermsPolicy"])
        or D(md.desk_terms["cashReserveUsd"]) != 0
    ):
        raise ValueError("SLEEVE_SECTORS_UNKNOWN")
    sectors = {}
    occupied_terms = {}
    all_pos = (
        await db.scalars(
            select(Position).where(
                Position.scope == scope,
                Position.account_id == desk,
                Position.terms["plan"]["groupMode"]
                .as_string()
                .in_(
                    [v["bracket_profile"] for v in catalog.execution_registry().values()]
                    + ["OWNER_ONCE_PAPER_BRACKET_VALIDATION_V1"]
                ),
            )
        )
    ).all()
    prior = []
    held = []
    heat = D(0)
    reserved = D(0)
    owned_orders = set()
    for x in all_pos:
        o = x.observation or {}
        p = x.terms["plan"]
        if free and p["underwriting"].get("feePolicy") != free_paper.VERSION:
            raise ValueError("MIXED_SLEEVE_POLICY")
        prior.append([x.id, x.state, x.observation])
        if x.state == "ENTRY_SKIPPED" or (
            x.state == "CLOSED"
            and o.get("filled") == "0"
            and o.get("owned") == 0
            and o.get("executions") == {}
            and o.get("workingIds") == []
        ):
            continue
        if (
            x.state not in {"CLOSED", "PROTECTED", "AUTHORIZED", "ENTRY_WORKING"}
            or p["account"] != native
        ):
            raise ValueError("STANDING_PRIOR_COMMITMENT_UNRESOLVED")
        n = D(str(o.get("owned", 0)))
        ids = set(o.get("nativeOrders", {}).values())
        ids.update(k for legs in o.get("nativeChildren", {}).values() for k in legs)
        claim = await db.scalar(
            select(MomentumWrite.id).where(
                MomentumWrite.position_id == x.id,
                MomentumWrite.command["kind"].as_string() == "ENTRY",
            )
        )
        parent = o.get("entryParent")
        if (
            not parent
            and (claim or x.state != "AUTHORIZED")
            or parent
            and (parent["client_order_id"] != claim or o["nativeOrders"].get(claim) != parent["id"])
        ):
            raise ValueError("SLEEVE_PARENT_BINDING_UNKNOWN")
        execution_ids = o.get("executions", {})
        fills = [
            f
            for f in snap["activities"]
            if f["activity_type"] == "FILL" and f["id"] in execution_ids
        ]
        debit = reservation_breakdown(
            p,
            parent,
            [f for f in fills if f["side"] == "buy"],
            sold_qty=sum(D(f["qty"]) for f in fills if f["side"] == "sell"),
        )
        if (
            debit["ownedQty"] != n
            or len(fills) != len(execution_ids)
            or x.state not in {"CLOSED", "AUTHORIZED"}
            and not snap["start"] - timedelta(seconds=15) <= paper.stamp(o["at"]) <= snap["at"]
        ):
            raise ValueError("SLEEVE_PRIOR_EXECUTIONS_OR_OBSERVATION_CHANGED")
        if debit["reservedQty"]:
            reserved += debit["reservedCash"]
            heat += debit["reservedRisk"]
            sector = p["underwriting"]["sector"]
            if not p["underwriting"]["sectorRef"]:
                raise ValueError("SLEEVE_SECTORS_UNKNOWN")
            sectors.setdefault(sector, D(0))
            sectors[sector] += debit["reservedQty"] * D(p["limit"])
            occupied_terms[p["asset"]] = dict(symbol=p["symbol"], sector=sector)
        if x.state in {"AUTHORIZED", "ENTRY_WORKING"}:
            if n or fills or p["asset"] in held or p["asset"] in snap["externalAssets"]:
                raise ValueError("SLEEVE_PENDING_OWNERSHIP_CHANGED")
            if parent:
                native_rows = [r for r in snap["orders"] if r["asset_id"] == p["asset"]]
                match = [r for r in native_rows if r["id"] == parent["id"]]
                if (
                    len(match) != 1
                    or any(match[0].get(k) != v for k, v in parent.items())
                    or any(
                        r["id"] not in ids
                        or (
                            r["id"] != parent["id"]
                            and (r["status"] != "held" or r["side"] != "sell")
                        )
                        for r in native_rows
                    )
                ):
                    raise ValueError("SLEEVE_WORKING_PARENT_OR_CONTINGENCIES_CHANGED")
                owned_orders.update(r["id"] for r in native_rows)
            held.append(p["asset"])
            continue
        cost_pending = False
        if x.state == "CLOSED":
            if (
                n
                or o["workingIds"]
                or (not free and (o.get("realizedNetUsd") is None or not o.get("feeEvidenceRef")))
            ):
                raise ValueError("STANDING_ACTUAL_FINAL_FEES_REQUIRED")
            if "riskEpoch" in base:
                item = snap["v2Ledger"]["trades"][x.id]
                fee = D(item["postedUsd"]) + D(item["reserveUsd"])
                fee_ref = digest(item)
                cost_pending = item["finalNetUsd"] is None
            elif free and o.get("realizedNetUsd") is None and not o.get("feeEvidenceRef"):
                fee, fee_ref = (
                    free_paper.conservative_cost(snap, base, p["feeBoundUsd"]),
                    free_paper.VERSION,
                )
                cost_pending = True
            elif D(o["realizedGrossUsd"]) - D(o["feesUsd"]) != D(o["realizedNetUsd"]):
                raise ValueError("STANDING_FINAL_ACCOUNTING_CHANGED")
            else:
                fee, fee_ref = o["feesUsd"], o["feeEvidenceRef"]
        else:
            asset = p["asset"]
            native_orders = [r for r in snap["orders"] if r["asset_id"] == asset]
            if debit["reservedQty"]:
                parents = [r for r in native_orders if r["id"] == parent["id"]]
                if len(parents) != 1 or any(parents[0].get(k) != v for k, v in parent.items()):
                    raise ValueError("SLEEVE_PARTIAL_PARENT_CHANGED")
                owned_orders.add(parent["id"])
            legs = [r for r in native_orders if r["id"] != parent["id"]]
            tp = [r for r in legs if r["type"] == "limit"]
            sl = [r for r in legs if r["type"] == "stop"]
            if (
                asset in held
                or n <= 0
                or n != D(str(o["protected"]))
                or len(legs) != 2
                or len(tp) != 1
                or len(sl) != 1
                or set(o["workingIds"]) != {r["id"] for r in native_orders}
                or not set(o["workingIds"]) <= ids
                or any(
                    r["symbol"] != p["symbol"]
                    or r["side"] != "sell"
                    or r["time_in_force"] != "gtc"
                    or r["extended_hours"] is not False
                    or r["status"] != "new"
                    or D(r["qty"]) != n
                    or D(r["filled_qty"]) != 0
                    for r in legs
                )
                or sl[0].get("limit_price") is not None
                or D(sl[0]["stop_price"]) != D(p["stop"])
                or D(tp[0]["limit_price"]) != D(p["target"])
            ):
                raise ValueError("STANDING_NATIVE_COVERAGE_CHANGED")
            fee_obs = settlement(p, o["executions"], "0")
            if free and not fee_obs["feeEvidenceRef"]:
                fee, fee_ref = (
                    free_paper.conservative_cost(snap, base, p["feeBoundUsd"]),
                    free_paper.VERSION,
                )
                cost_pending = True
            elif not fee_obs["feeEvidenceRef"]:
                raise ValueError("STANDING_ACTUAL_OPEN_FEES_REQUIRED")
            else:
                fee, fee_ref = fee_obs["feesUsd"], fee_obs["feeEvidenceRef"]
            pos = [r for r in snap["positions"] if r["asset_id"] == asset]
            if len(pos) != 1 or D(pos[0]["qty"]) != n or pos[0]["symbol"] != p["symbol"]:
                raise ValueError("STANDING_NATIVE_POSITION_CHANGED")
            held.append(asset)
            owned_orders.update(o["workingIds"])
            v = D(pos[0]["market_value"])
            sector = p["underwriting"]["sector"]
            if not p["underwriting"]["sectorRef"]:
                raise ValueError("SLEEVE_SECTORS_UNKNOWN")
            sectors[sector] = sectors.get(sector, D(0)) + v
            occupied_terms[asset] = dict(symbol=p["symbol"], sector=sector)
            heat += max(debit["openRisk"], v - n * D(p["stop"])) + (
                D(0) if debit["reservedQty"] else D(p["feeBoundUsd"])
            )
        lots.append(
            dict(
                asset=p["asset"],
                symbol=p["symbol"],
                owned=n,
                ids=ids,
                executions=o["executions"],
                gross=o.get("realizedGrossUsd"),
                fee=fee,
                feeRef=fee_ref,
                costPending=cost_pending,
            )
        )
    if base.get("legacyCommissioning"):
        owned_orders.update(snap["legacyLot"]["working"])
        sectors[free_paper.BUCKET] = sectors.get(free_paper.BUCKET, D(0)) + D(
            snap["legacyLot"]["mark"]
        )
    if set(snap["openOrderIds"]) != owned_orders:
        raise ValueError("UNATTRIBUTED_OPEN_ORDER")
    hist = (
        await db.scalars(
            select(Raw).where(Raw.scope == scope + minute_series(base), Raw.account_id == desk)
        )
    ).all()
    if any(x.id != raw_id(scope, desk, native, base, paper.stamp(x.body["at"])) for x in hist):
        raise ValueError("SLEEVE_MINUTE_ID_CHANGED")
    current = raw_sample(snap, base, snap["at"])
    sequence = [r.body for r in hist]
    if "openingObservation" in base:
        sequence.append(base["openingObservation"] | {"baselineRef": digest(base)})
    if current not in sequence:
        sequence.append(current)
    stats = replay(base, sequence, snap, lots)
    if "riskEpoch" in base and not base.get("legacyCommissioning"):
        spy = snap["v2Ledger"]["trades"][base["commissioningLot"]["id"]]
        # The opening debit is already in openingEquity. Only a later increase
        # is additionally charged. Do not spend released historical reserves.
        debit = max(D(0), D(base["fees"]["provisionalNetUsd"]) - D(spy["provisionalNetUsd"]))
        for key in ("equity", "freeSleeveCash"):
            stats[key] = str(D(stats[key]) - debit)
    stats["freeSleeveCash"] = str(
        D(stats["freeSleeveCash"]) - reserved - (D(hold["cashHoldUsd"]) if hold else 0)
    )
    stats["reservedAccountCash"] = str(reserved)
    return dict(
        sourcePolicy=swing.MARK,
        native=native,
        baselineRef=digest(base),
        **{"spyTerminalReceipt" if isolated else "mechanicalReceipt": proof},
        historyRef=digest(sorted(digest(v) for v in sequence)),
        historyComplete=True,
        blockers=[],
        openAndReservedRisk=str(heat),
        **(
            {"legacyStateRef": snap["legacyStateRef"], "rankedRoom": snap["rankedRoom"]}
            if base.get("legacyCommissioning")
            else {}
        ),
        occupiedSleeveAssets=sorted(held),
        sectorExposure={k: str(v) for k, v in sectors.items()},
        occupiedTerms=occupied_terms,
        nativeBookRef=swing.native_ref(snap),
        positionLedgerRef=digest(sorted(prior)),
        **stats,
    )


async def publish(db, desk, native, snap, now):
    scope = settings.gate_scope
    base = await baseline(db, desk, native)
    raw_sample(snap, base, now)
    if snap["native"] != native:
        raise ValueError("SLEEVE_MINUTE_BINDING_CHANGED")
    g = await grant.active(db, scope, desk, native, now)
    free = g["policy"].get("riskPolicy") == free_paper.VERSION
    isolated = g["policy"].get("pilotPolicy") == pilot.POLICY
    if ("riskEpochTerms" in g["policy"]) != ("riskEpoch" in base):
        raise ValueError("RISK_EPOCH_POLICY_MISMATCH")
    if isolated:
        proof = await pilot.admission(
            db,
            scope,
            desk,
            native,
            now,
            g["policy"]["pilotLimits"],
            snap=snap,
            hold=g["policy"].get("historicalReservation"),
            forward="riskEpochTerms" in g["policy"],
            legacy=g["policy"].get("legacyCommissioning"),
        )
    else:
        proof = await grant.require_validation(
            db,
            scope,
            desk,
            native,
            **({"free": True} if free else {}),
            **({"at_open": True} if timing.fields(g["policy"]) else {}),
        )
    mark = await portfolio(
        db,
        desk,
        native,
        proof,
        snap,
        base,
        free=free,
        isolated=isolated,
        hold=g["policy"].get("historicalReservation"),
    )
    await db.execute(
        insert(RiskSnapshot)
        .values(
            id=digest([scope, desk, snap["at"].isoformat(), mark]),
            scope=scope + ":standing-sleeve",
            funded_account_id=desk,
            as_of_utc=snap["at"],
            equity_usd=D(snap["accountEquity"]),
            household_equity_usd=D(snap["accountEquity"]),
            risk_fraction=D(".005"),
            momentum_marks=mark,
        )
        .on_conflict_do_nothing()
    )
