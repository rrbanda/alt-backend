"""AR-002/004, BT1/BT3. Immutable legacy identity and mark-sensitive shared capacity."""

from datetime import timedelta
from decimal import ROUND_CEILING
from decimal import Decimal as D

from sqlalchemy import text

from app.brokers import alpaca_paper as paper
from app.research.decisions import digest
from app.services import auto_ranked_pilot as pilot
from app.services.mechanical_history import execution_book

VERSION = "PROTECTED_LEGACY_COMMISSIONING_V1"
EPOCH = "PILOT_RISK_EPOCH_PROTECTED_LEGACY_V1"
LIMITS = dict(
    perRankedUsd="10.00",
    rankedAggregateUsd="10.00",
    legacyAllowanceUsd="6.44",
    combinedUsd="16.44",
    aaplReservedUsd="16.68",
    totalUsd="33.12",
    legacyFeeUsd="0.06",
)


def number(value):
    v = D(str(value))
    if not v.is_finite() or v < 0:
        raise ValueError("INVALID_COEXISTENCE_AMOUNT")
    return v


def capacity(entry, stop, mark, qty, *, ranked=0, other=0):
    entry, stop, mark = map(number, (entry, stop, mark))
    if type(qty) is not int or qty != 1 or not 0 < stop < entry or mark <= 0:
        raise ValueError("VERIFIED_LEGACY_SHARE_REQUIRED")
    charge = (max(entry - stop, mark - stop, D(0)) * qty + D(".06")).quantize(
        D(".01"), rounding=ROUND_CEILING
    )
    ranked, other = number(ranked), number(other)
    return charge, max(D(0), min(D(10) - ranked, D("16.44") - charge - ranked - other))


async def contract(db, scope, desk, native):
    row = (
        await db.execute(
            text("""select a.ref,a.body,e.body as entry,r.body as obs,
        s.baseline from spy_smoke_approval a join standing_sleeves s using(native)
        join spy_smoke_events e on e.ref=a.ref and e.event='ENTRY'
        join lateral(select body from spy_smoke_events where ref=a.ref and event like 'READ:%'
           and body->>'state'='PROTECTED' order by at limit 1) r on true
        where a.native=:n and a.body->>'desk'=:d and a.body->>'scope'=:s
        and a.issuer='alt_paper_control'"""),
            dict(s=scope, d=desk, n=native),
        )
    ).one()
    if (
        digest(row.body) != row.ref
        or row.body["native"] != native
        or not native.endswith("7e7f")
        or row.entry["client"] != "spy-" + row.ref[:40]
        or len(row.baseline["externalAssets"]) != 1
    ):
        raise ValueError("LEGACY_ORIGIN_UNKNOWN")
    legs = {kind: i for i, kind, _ in row.obs["legs"]}
    terms = row.entry["terms"]
    return dict(
        version=VERSION,
        epochPolicy=EPOCH,
        limits=LIMITS.copy(),
        account=native,
        smoke=row.ref,
        client=row.entry["client"],
        asset=row.body["asset"],
        symbol="SPY",
        qty=1,
        parent=row.obs["parent"],
        target=legs["limit"],
        stop=legs["stop"],
        originalLimit=terms["limit"],
        stopPrice=terms["stop"],
        targetPrice=terms["target"],
        fillPrice=row.obs["entryFillPrice"],
        buyExecutions=row.obs["executions"],
        externalAsset=row.baseline["externalAssets"][0],
        externalSymbol="AMZN",
        externalQty=74,
        originalTicket=row.body["original"],
        baselineRef=digest(row.baseline),
        maxPossibleOwnedAndContingentShares=3,
        combinedEntryNotionalUsd=str(number(row.obs["entryFillPrice"]) + D("1350.82")),
        combinedCashCommitmentUsd=str(number(row.obs["entryFillPrice"]) + D("1350.88") + D(".06")),
        legacyAuthority="OBSERVE_ORIGINAL_NATIVE_EXITS_ONLY",
    )


def guard_handoff(pin, plan, book):
    if (
        plan.get("legacyCommissioning") != pin
        or plan["symbol"] in ("SPY", "AMZN", "AAPL")
        or plan["legacyStateRef"] != book["legacyStateRef"]
    ):
        raise ValueError("COMBINED_RISK_OR_LEGACY_STATE_CHANGED")
    risk = number(plan["limit"]) - number(plan["stop"]) + number(plan["feeBoundUsd"])
    charge = number(book["legacyCharge"])
    if (
        risk <= 0
        or risk > 10
        or risk > number(book["rankedRoom"])
        or risk + charge > D("16.44")
        or risk + charge + number(plan["historicalReservation"]["plannedRiskHoldUsd"]) > D("33.12")
    ):
        raise ValueError("COMBINED_RISK_OR_LEGACY_STATE_CHANGED")


FIELDS = (
    "id",
    "client_order_id",
    "asset_id",
    "symbol",
    "type",
    "side",
    "status",
    "qty",
    "filled_qty",
    "limit_price",
    "stop_price",
    "time_in_force",
    "extended_hours",
    "replaces",
    "replaced_by",
)


def bracket(pin, parent, direct, snap, *, commissioning):
    """Exact nested, direct and working views plus independently attributed activity/inventory."""
    qty = number(pin["qty"])
    if (
        qty != 1
        or not parent
        or parent["client_order_id"] != pin["client"]
        or parent["id"] != pin["parent"]
        or parent["order_class"] != "bracket"
        or parent["type"] != "limit"
        or parent["side"] != "buy"
        or parent["status"] != "filled"
        or number(parent["limit_price"]) != number(pin["originalLimit"])
    ):
        raise ValueError("PARTITION_PARENT_CHANGED")
    kids = parent.get("legs") or []
    ids = {pin["target"], pin["stop"]}
    if (
        len(ids | {parent["id"]}) != 3
        or len(kids) != 2
        or len(direct) != 2
        or {r["id"] for r in kids} != ids
        or {r["id"] for r in direct} != ids
    ):
        raise ValueError("PARTITION_CHILD_IDS_CHANGED")
    orders = {r["id"]: r for r in [parent, *direct]}
    for r in [parent, *kids, *direct]:
        if (
            r["symbol"] != pin["symbol"]
            or r["asset_id"] != pin["asset"]
            or number(r["qty"]) != qty
            or number(r["filled_qty"]) != int(r["status"] == "filled")
            or r["time_in_force"] != "gtc"
            or r["extended_hours"] is not False
            or r.get("replaced_by")
            or r.get("replaces")
        ):
            raise ValueError("PARTITION_ORDER_CHANGED")
        if r is not parent and (
            r["side"] != "sell"
            or r.get("parent_order_id", parent["id"]) != parent["id"]
            or r.get("legs")
            or any(r.get(k) != orders[r["id"]].get(k) for k in FIELDS)
            or (
                r["id"] == pin["target"]
                and (r["type"] != "limit" or number(r["limit_price"]) != number(pin["targetPrice"]))
            )
            or (
                r["id"] == pin["stop"]
                and (
                    r["type"] != "stop"
                    or number(r["stop_price"]) != number(pin["stopPrice"])
                    or r.get("limit_price") is not None
                )
            )
        ):
            raise ValueError("PARTITION_CHILD_CHANGED")
    bought, sold, flow, executions = execution_book(list(orders.values()), snap["activities"])
    pos = [
        p
        for p in snap["positions"]
        if p["asset_id"] == pin["asset"] or p["symbol"] == pin["symbol"]
    ]
    owned = bought - sold
    if (
        bought != 1
        or sold not in (0, 1)
        or len(pos) != int(owned)
        or (
            pos
            and (
                pos[0]["side"] != "long"
                or number(pos[0]["qty"]) != 1
                or pos[0]["asset_id"] != pin["asset"]
                or pos[0]["symbol"] != pin["symbol"]
            )
        )
    ):
        raise ValueError("PARTITION_INVENTORY_CHANGED")
    status = (orders[pin["target"]]["status"], orders[pin["stop"]]["status"])
    opens = [
        r for r in snap["orders"] if r["asset_id"] == pin["asset"] or r["symbol"] == pin["symbol"]
    ]
    working = {r["id"] for r in opens}
    if any(
        r["id"] not in ids or any(r.get(k) != orders[r["id"]].get(k) for k in FIELDS) for r in opens
    ):
        raise ValueError("PARTITION_OPEN_ORDER_CHANGED")
    if owned:
        if not (
            (status == ("new", "held") and working == {pin["target"]})
            or (status == ("new", "new") and working == ids)
        ):
            raise ValueError("PARTITION_PROTECTION_UNVERIFIED")
    elif working or sorted(status) not in (["canceled", "filled"], ["expired", "filled"]):
        raise ValueError("PARTITION_EXIT_NOT_TERMINAL")
    mark = number(pos[0]["market_value"]) if pos else D(0)
    if pos and (mark <= 0 or abs(number(pos[0]["current_price"]) - mark) > D(".01")):
        raise ValueError("PARTITION_MARK_UNKNOWN")
    if commissioning and (
        not pin["buyExecutions"].items() <= executions.items()
        or (owned and -flow != number(pin["fillPrice"]))
    ):
        raise ValueError("LEGACY_EXECUTION_CHANGED")
    return dict(
        id=pin["id"],
        symbol=pin["symbol"],
        asset=pin["asset"],
        orders=sorted(orders),
        executions=executions,
        owned=int(owned),
        mark=str(mark),
        working=sorted(working),
        gross=str(flow) if not owned else None,
        bound=pin["bound"],
    )


async def account_partition(db, pin, hold, snap, reader, clock, *, own=None):
    from app.services.pilot_cost_ledger import reconcile, single_trade_cat

    n = pin["account"]
    scope, desk = (
        await db.execute(
            text("""select scope,desk from standing_sleeves
        where native=:n"""),
            dict(n=n),
        )
    ).one()
    if (
        pin != await contract(db, scope, desk, n)
        or hold != await pilot.original_hold(db, scope, desk, n)
        or hold["ticket"] != pin["originalTicket"]
        or hold["plannedRiskHoldUsd"] != "16.68"
        or hold["cashHoldUsd"] != "350.88"
        or snap["native"] != n
    ):
        raise ValueError("COEXISTENCE_CONTRACT_CHANGED")
    account = await reader("/account")
    paper.check_identity(account, n)
    if await reader.parent(hold["client"]) is not None:
        raise ValueError("HISTORICAL_AAPL_ORDER_IDENTIFIED")
    spy = await bracket_read(reader, pin | dict(id=pin["smoke"], bound=".06"), snap, True)
    lots = [spy]
    rows = (
        (
            await db.execute(
                text("""select p.id,p.scope,p.account_id,p.state,p.terms,
        (select w.id from momentum_writes w where w.position_id=p.id and w.command->>'kind'='ENTRY') as claim,
        g.policy,g.id as grant_id from momentum_run_positions p join accounts a on a.id=p.account_id
        left join standing_grants g on g.id=p.terms->'plan'->>'standingGrant'
        where a.broker_account_ref=:n"""),
                dict(n=n),
            )
        )
        .mappings()
        .all()
    )
    live = 0
    for row in rows:
        p = row["terms"]["plan"]
        from app.services.one_shot_validation import PROFILE, plan_bound, receipt

        validation = p.get("groupMode") == PROFILE
        if validation:
            owner_terms = await receipt(db, row["id"], desk, n)
            plan_bound(p, owner_terms, row["id"])
        if (
            row["account_id"] != desk
            or row["scope"] != scope
            or p.get("legacyCommissioning") != pin
            or not validation
            and (
                not row["policy"]
                or row["policy"].get("legacyCommissioning") != pin
                or digest(row["policy"]) != row["grant_id"]
            )
            or p["id"] != row["id"]
            or p["symbol"] in ("AAPL", "SPY", "AMZN")
            or p["asset"] in (pin["asset"], pin["externalAsset"])
        ):
            raise ValueError("UNIDENTIFIED_RANKED_OWNERSHIP")
        if not row["claim"]:
            if row["state"] in ("ENTRY_SKIPPED", "AUTHORIZED"):
                continue
            raise ValueError("RANKED_SLOT_RESERVED")
        cid = "mom-" + digest([scope, n, p["id"], "ENTRY", "entry"])[:40]
        if row["claim"] != cid:
            raise ValueError("RANKED_ENTRY_CLAIM_CHANGED")
        par = await reader.ranked_parent(cid)
        if row["id"] == own and par is not None:
            raise ValueError("RANKED_PARENT_ALREADY_AT_BROKER")
        if par is None:
            if row["id"] == own:
                continue  # final handoff only; actual POST still single-claim fenced
            raise ValueError("RANKED_PARENT_UNKNOWN")
        if par.get("filled_qty") == "0" and par["status"] in ("canceled", "expired", "rejected"):
            if row["state"] != "CLOSED":
                raise ValueError("RANKED_NO_FILL_NOT_RECONCILED")
            continue
        legs = {x["type"]: x["id"] for x in (par.get("legs") or [])}
        if set(legs) != {"limit", "stop"}:
            raise ValueError("RANKED_BRACKET_REQUIRED")
        rp = dict(
            id=row["id"],
            client=cid,
            parent=par["id"],
            target=legs["limit"],
            stop=legs["stop"],
            asset=p["asset"],
            symbol=p["symbol"],
            qty=p["units"],
            originalLimit=p["limit"],
            targetPrice=p["target"],
            stopPrice=p["stop"],
            bound=p["feeBoundUsd"],
        )
        direct = [await reader.order(i) for i in legs.values()]
        if par["status"] in ("new", "accepted", "pending_new") and number(par["filled_qty"]) == 0:
            if (
                par["client_order_id"] != cid
                or par["symbol"] != p["symbol"]
                or par["asset_id"] != p["asset"]
                or par["side"] != "buy"
                or par["type"] != "limit"
                or par["order_class"] != "bracket"
                or number(par["qty"]) != 1
                or number(par["limit_price"]) != number(p["limit"])
                or par["time_in_force"] != "gtc"
                or par["extended_hours"] is not False
                or par.get("replaces")
                or par.get("replaced_by")
                or len(direct) != 2
                or len({par["id"], *legs.values()}) != 3
                or len(par["legs"]) != 2
            ):
                raise ValueError("RANKED_WORKING_PARENT_CHANGED")
            ids = {r["id"]: r for r in [par, *direct]}
            for k in par["legs"]:
                r = ids[k["id"]]
                if (
                    any(r.get(f) != k.get(f) for f in FIELDS)
                    or r["status"] != "held"
                    or number(r["qty"]) != 1
                    or number(r["filled_qty"]) != 0
                    or r["side"] != "sell"
                    or r["asset_id"] != p["asset"]
                    or r["symbol"] != p["symbol"]
                    or r["time_in_force"] != "gtc"
                    or r["extended_hours"] is not False
                    or r.get("replaces")
                    or r.get("replaced_by")
                    or r.get("parent_order_id", par["id"]) != par["id"]
                    or number(r["limit_price"] if r["type"] == "limit" else r["stop_price"])
                    != number(p["target"] if r["type"] == "limit" else p["stop"])
                ):
                    raise ValueError("RANKED_HELD_CHILD_CHANGED")
            work = [o for o in snap["orders"] if o["asset_id"] == p["asset"]]
            if par["id"] not in {o["id"] for o in work} or any(
                o["id"] not in ids or any(o.get(f) != ids[o["id"]].get(f) for f in FIELDS)
                for o in work
            ):
                raise ValueError("RANKED_WORKING_BOOK_CHANGED")
            lot = dict(
                id=p["id"],
                symbol=p["symbol"],
                asset=p["asset"],
                orders=sorted(ids),
                executions={},
                owned=0,
                mark="0",
                working=sorted(o["id"] for o in work),
                gross=None,
                bound=p["feeBoundUsd"],
                pendingEntry=True,
            )
        else:
            lot = bracket(rp, par, direct, snap, commissioning=False)
        lots.append(lot)
        if validation:
            lot["resultClass"] = "EXECUTION_VALIDATION_ONLY"
        if row["state"] in ("CLOSED", "ENTRY_SKIPPED") and (lot["owned"] or lot["working"]):
            raise ValueError("CLOSED_RANKED_POSITION_HAS_EXPOSURE")
        live += int(bool(lot["owned"] or lot.get("pendingEntry")))
    if live > 1:
        raise ValueError("MULTIPLE_RANKED_LOTS")
    base = await db.scalar(text("select baseline from standing_sleeves where native=:n"), dict(n=n))
    proofs = await single_trade_cat(base, snap, account, reader)
    ledger = reconcile(base, snap, lots, partitioned=True, cat_proofs=proofs)
    paper.check_identity(await reader("/account"), n)
    if not clock() - timedelta(seconds=5) <= snap["start"] <= snap["at"] <= clock():
        raise ValueError("COEXISTENCE_BOOK_STALE")
    charge, room = (
        capacity(pin["fillPrice"], pin["stopPrice"], spy["mark"], spy["owned"])
        if spy["owned"]
        else (D(0), D(10))
    )
    proof = digest([digest(pin), spy["owned"], spy["working"], spy["executions"]])
    return dict(
        legacyLot=spy,
        rankedOutstanding=live,
        legacyCharge=str(charge),
        rankedRoom=str(room),
        legacyStateRef=proof,
        ownerPartitionRef=digest(pin),
        v2Ledger=ledger,
        checkedHistoricalHold=digest(hold),
    )


async def bracket_read(reader, pin, snap, commissioning):
    parent = await reader.parent(pin["client"])
    direct = [await reader.order(pin[k]) for k in ("target", "stop")]
    return bracket(pin, parent, direct, snap, commissioning=commissioning)


async def monitor_cash(db, scope, desk, native, snap, reader, obs, clock, *, save_terminal=False):
    from app.services.pilot_risk_epoch import load

    epoch = await load(db, scope, desk, native)
    if not epoch or not epoch.get("legacyCommissioning"):
        return obs
    hold = await pilot.original_hold(db, scope, desk, native)
    parts = await account_partition(db, epoch["legacyCommissioning"], hold, snap, reader, clock)
    l = parts["legacyLot"]  # noqa: E741
    if (
        obs["executions"] != l["executions"]
        or int(obs["owned"]) != l["owned"]
        or obs["state"] != ("PROTECTED" if l["owned"] else "FLAT")
    ):
        raise ValueError("LEGACY_CHANGED_DURING_RECONCILIATION")
    if save_terminal and obs["state"] == "FLAT":
        await persist(db, parts["v2Ledger"])
    return obs | dict(
        legacyOnlyCashComparison=obs["cashTied"],
        cashTied=True,
        cashBasis="ACCOUNT_WIDE_VERIFIED_OWNERSHIP_PARTITION",
        partitionDigest=digest(parts["v2Ledger"]),
    )


async def persist(db, ledger):
    import json

    n = ledger["native"]
    await db.execute(
        text("select pg_advisory_xact_lock(hashtextextended(:k,0))"), {"k": "v2-cost-ledger:" + n}
    )
    previous = await db.scalar(
        text("select body from pilot_cost_receipts where native=:n order by seq desc limit 1"),
        {"n": n},
    )
    if previous and any(not previous[k].items() <= ledger[k].items() for k in ("fills", "fees")):
        raise ValueError("LEGACY_POSTING_HISTORY_CHANGED")
    await db.execute(
        text("""insert into pilot_cost_receipts(native,ref,body)
        values(:n,:r,cast(:b as jsonb)) on conflict(ref) do nothing"""),
        dict(n=n, r=digest(ledger), b=json.dumps(ledger)),
    )
