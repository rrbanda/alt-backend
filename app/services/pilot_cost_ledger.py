"""Flat-book V2 reconciliation. Reserves never enter the broker cash equation."""

import json
from datetime import timedelta
from decimal import Decimal as D

from sqlalchemy import text

from app.brokers.alpaca_paper import stamp
from app.research.alt_mom import ET
from app.research.decisions import digest


async def single_trade_cat(base, snap, account, reader):
    """Attribute a closed-day CAT posting only by exhaustive, independently matched fills."""
    from app.brokers.alpaca_paper import check_identity

    check_identity(account, snap["native"])
    proofs = {}
    rows = snap["activities"]
    first = stamp(base["at"]).astimezone(ET).date().isoformat()
    today = snap["at"].astimezone(ET).date().isoformat()
    for r in rows:
        if r["activity_type"] != "FEE" or r.get("symbol") or r.get("order_id"):
            continue
        day = r["date"]
        if not first <= day < today:
            continue
        desc = f"CAT fee for proceed of 1 trades on {day} by {account['account_number']}"
        if (
            r.get("description") != desc
            or r.get("status") != "executed"
            or r.get("currency") != "USD"
            or D(r["net_amount"]) != D("-.01")
        ):
            continue
        if sum(f.get("description") == desc for f in rows) != 1:
            raise ValueError("V2_AMBIGUOUS_CAT_POSTINGS")
        # Include fills before the sleeve baseline in this count: an external
        # or earlier same-day fill makes the broker's one-trade note ambiguous.
        cohort = [
            f
            for f in rows
            if f["activity_type"] == "FILL"
            and stamp(f["transaction_time"]).astimezone(ET).date().isoformat() == day
        ]
        independent = await reader.day_fills(day)
        if (
            len(cohort) != 1
            or len(independent) != 1
            or independent[0] != cohort[0]
            or D(cohort[0]["qty"]) != 1
            or not cohort[0].get("order_id")
        ):
            raise ValueError("V2_CAT_FILL_COHORT_NOT_UNIQUE")
        f = cohort[0]
        proofs[r["id"]] = dict(
            basis="AUTHENTICATED_SINGLE_TRADE_CAT_V1",
            native=snap["native"],
            day=day,
            fee=digest(r),
            fill=f["id"],
            fillEvidence=digest(f),
            order=f["order_id"],
            dayResponse=digest(independent),
        )
    return proofs


def reconcile(base, snap, lots, *, partitioned=False, cat_proofs=None):
    if partitioned:
        positions = {(base["externalAssets"][0], "AMZN", "long", D(74))}
        order_ids = set()
        for lot in lots:
            if lot["owned"]:
                pos = (lot["asset"], lot["symbol"], "long", D(lot["owned"]))
                if pos in positions or lot["owned"] != 1:
                    raise ValueError("AMBIGUOUS_OWNED_POSITION")
                positions.add(pos)
            if order_ids.intersection(lot["working"]):
                raise ValueError("AMBIGUOUS_WORKING_ORDER")
            order_ids.update(lot["working"])
        actual = [(p["asset_id"], p["symbol"], p["side"], D(p["qty"])) for p in snap["positions"]]
        if (
            not snap["reconciled"]
            or len(base["externalAssets"]) != 1
            or len(actual) != len(positions)
            or set(actual) != positions
            or sorted(snap["openOrderIds"]) != sorted(order_ids)
            or sorted(o["id"] for o in snap["orders"]) != sorted(order_ids)
        ):
            raise ValueError("UNPARTITIONED_ACCOUNT_EXPOSURE")
    elif (
        not snap["reconciled"]
        or snap["orders"]
        or snap["openOrderIds"]
        or [(p["asset_id"], p["symbol"], p["side"], D(p["qty"])) for p in snap["positions"]]
        != [(base["externalAssets"][0], "AMZN", "long", D(74))]
        or len(base["externalAssets"]) != 1
    ):
        raise ValueError("V2_FLAT_BOOK_REQUIRED")
    began = stamp(base["at"])
    cash = D(base["initialCash"])
    expected = {}
    owners = {}
    fees = {}
    fills = {}
    seen = set()
    for lot in lots:
        for i, h in lot["executions"].items():
            if i in expected:
                raise ValueError("V2_OVERLAPPING_FILLS")
            expected[i] = (lot["id"], h)
        for oid in lot["orders"]:
            if oid in owners:
                raise ValueError("V2_OVERLAPPING_ORDERS")
            owners[oid] = lot["id"]
    for r in snap["activities"]:
        i = r["id"]
        if not i or i in seen:
            raise ValueError("V2_ACTIVITY_ID_CONFLICT")
        seen.add(i)
        if r["activity_type"] == "FILL":
            at = stamp(r["transaction_time"])
            if at < began:
                continue
            if (
                at > snap["at"]
                or r["side"] not in ("buy", "sell")
                or i not in expected
                or owners.get(r["order_id"]) != expected[i][0]
                or digest([r["order_id"], r["qty"], r["price"], r["transaction_time"]])
                != expected[i][1]
                or D(r["qty"]) != 1
                or D(r["price"]) <= 0
            ):
                raise ValueError("V2_UNRECONCILED_FILL")
            fills[i] = r
            cash += D(r["price"]) * (1 if r["side"] == "sell" else -1)
        elif r["date"] >= began.astimezone(ET).date().isoformat():
            if (
                r["activity_type"] not in ("FEE", "FEE_TAF", "FEE_REG")
                or r["currency"] != "USD"
                or r["status"] != "executed"
                or D(r["net_amount"]) >= 0
            ):
                raise ValueError("V2_UNRECONCILED_ADJUSTMENT")
            matches = [
                l
                for l in lots  # noqa: E741
                if (
                    (r.get("order_id") in l["orders"])
                    if r.get("order_id")
                    else (r.get("symbol") == l["symbol"])
                )
            ]
            proof = (cat_proofs or {}).get(i)
            if proof and not matches and not r.get("symbol") and not r.get("order_id"):
                f_id = proof["fill"]
                if (
                    f_id not in expected
                    or proof["fee"] != digest(r)
                    or proof["native"] != snap["native"]
                    or expected[f_id][0] != owners.get(proof["order"])
                ):
                    raise ValueError("V2_CAT_LOT_BINDING_CONFLICT")
                matches = [l for l in lots if l["id"] == expected[f_id][0]]  # noqa: E741
            if len(matches) != 1:
                raise ValueError("V2_UNATTRIBUTED_POSTED_FEE")
            if r.get("symbol") not in (None, "", matches[0]["symbol"]):
                raise ValueError("V2_FEE_SYMBOL_CONFLICT")
            fees[i] = (matches[0]["id"], -D(r["net_amount"]), digest(r), r["date"])
            cash += D(r["net_amount"])
    if fills.keys() != expected.keys() or cash != D(snap["bookedCash"]):
        raise ValueError("V2_CASH_OR_FILL_COVERAGE_MISMATCH")
    results = {}
    daily = {}
    for lot in lots:
        rows = [fills[i] for i in lot["executions"]]
        owned = partitioned and lot["owned"] == 1
        if partitioned and lot.get("pendingEntry"):
            if (
                rows
                or lot["owned"]
                or not lot["working"]
                or any(k == lot["id"] for k, _, _, _ in fees.values())
            ):
                raise ValueError("UNRECONCILED_PENDING_ENTRY")
            results[lot["id"]] = dict(
                exitSession=None,
                grossUsd="0",
                postedUsd="0",
                reserveUsd=lot["bound"],
                provisionalNetUsd=None,
                finalNetUsd=None,
                finalEvidenceRef=None,
            )
            continue
        if sorted(r["side"] for r in rows) != (["buy"] if owned else ["buy", "sell"]) or any(
            r["symbol"] != lot["symbol"] for r in rows
        ):
            raise ValueError("V2_FLAT_ROUND_TRIP_REQUIRED")
        sell = next((r for r in rows if r["side"] == "sell"), None)
        paid = D(next(r for r in rows if r["side"] == "buy")["price"])
        gross = D(0) if owned else D(sell["price"]) - paid
        if (not owned and gross != D(lot["gross"])) or (owned and lot["gross"] is not None):
            raise ValueError("V2_GROSS_MISMATCH")
        posted = sum((v for k, v, _, _ in fees.values() if k == lot["id"]), D(0))
        budget = D(lot["bound"])
        if not budget.is_finite() or budget <= 0 or posted > budget:
            raise ValueError("V2_COST_RESERVE_EXCEEDED")
        final = lot.get("final")
        if final is not None and (
            not final["feeEvidenceRef"]
            or D(final["feesUsd"]) != posted
            or D(final["realizedNetUsd"]) != gross - posted
        ):
            raise ValueError("V2_FINAL_COST_POSTING_CONFLICT")
        reserve = D(0) if final else budget
        day = None if owned else stamp(sell["transaction_time"]).astimezone(ET).date().isoformat()
        if day is not None:
            daily[day] = daily.get(day, D(0)) + gross - reserve
        for k, v, _, date_ in fees.values():
            if k == lot["id"]:
                daily[date_] = daily.get(date_, D(0)) - v
        results[lot["id"]] = dict(
            exitSession=day,
            grossUsd=str(gross),
            postedUsd=str(posted),
            reserveUsd=str(reserve),
            provisionalNetUsd=str(gross - posted - reserve),
            finalNetUsd=str(gross - posted) if final else None,
            finalEvidenceRef=final["feeEvidenceRef"] if final else None,
        )
        if owned:
            results[lot["id"]].update(
                unrealizedUsd=str(D(lot["mark"]) - paid),
                paidUsd=str(paid),
                marketValueUsd=lot["mark"],
            )
        if lot.get("resultClass") == "EXECUTION_VALIDATION_ONLY":
            results[lot["id"]]["resultClass"] = "EXECUTION_VALIDATION_ONLY"
    return dict(
        basis="RECONCILED_PAPER_LEDGER",
        native=snap["native"],
        cashUsd=str(cash),
        fills={i: h for i, (_, h) in expected.items()},
        fees={i: f[2] for i, f in fees.items()},
        **({"feeAttribution": cat_proofs} if cat_proofs else {}),
        trades=results,
        daily={d: str(v) for d, v in daily.items()},
    )


async def current(db, scope, desk, native, snap, epoch):
    from app.services.momentum_pnl import settlement

    if (
        snap["native"] != native
        or not snap["reconciled"]
        or not snap["start"] <= snap["at"] <= snap["start"] + timedelta(seconds=5)
    ):
        raise ValueError("V2_UNVERIFIED_BOOK")
    await db.execute(
        text("select pg_advisory_xact_lock(hashtextextended(:k,0))"),
        {"k": "v2-cost-ledger:" + native},
    )
    original = await db.scalar(
        text("select baseline from standing_sleeves where native=:n"), dict(n=native)
    )
    lots = [epoch["commissioningLot"]]
    rows = (
        (
            await db.execute(
                text("""select p.id,p.terms,p.observation from momentum_run_positions p
        join accounts a on a.id=p.account_id where a.broker_account_ref=:n and p.state='CLOSED'"""),
                dict(n=native),
            )
        )
        .mappings()
        .all()
    )
    for row in rows:
        p = row["terms"]["plan"]
        o = row["observation"]
        if o.get("filled") == "0" and o.get("executions") == {} and o.get("owned") == 0:
            continue
        if (p["scope"], p["desk"], p["account"], p.get("riskEpoch")) != (
            scope,
            desk,
            native,
            epoch["consent"],
        ):
            raise ValueError("V2_UNKNOWN_CLOSED_POSITION")
        ids = set(o["nativeOrders"].values())
        ids.update(i for children in o["nativeChildren"].values() for i in children)
        final = settlement(p, o["executions"], o["realizedGrossUsd"])
        lots.append(
            dict(
                id=row["id"],
                symbol=p["symbol"],
                orders=sorted(ids),
                executions=o["executions"],
                gross=o["realizedGrossUsd"],
                bound=p["feeBoundUsd"],
                final=final if final["feeEvidenceRef"] else None,
            )
        )
    result = reconcile(original, snap, lots)
    # Content-addressed receipts survive restarts and late postings. Do not
    # accept disappearing/replaced activities even when their amounts offset.
    prev = (
        await db.scalar(
            text("""select body from pilot_cost_receipts where native=:n
        order by seq desc limit 1"""),
            dict(n=native),
        )
    ) or epoch["openingLedger"]
    if any(not prev[k].items() <= result[k].items() for k in ("fills", "fees")):
        raise ValueError("V2_POSTED_HISTORY_CHANGED")
    ref = digest(result)
    await db.execute(
        text("""insert into pilot_cost_receipts(native,ref,body)
        values(:n,:r,cast(:b as jsonb)) on conflict(ref) do nothing"""),
        dict(n=native, r=ref, b=json.dumps(result)),
    )
    return result


def loss_headroom(ledger, day):
    # Unfinalized earlier costs can still post today. Today's trade reserves
    # are already included in the current session projection.
    return (
        D(ledger["daily"].get(str(day), "0"))
        + sum((min(D(0), D(t.get("unrealizedUsd", "0"))) for t in ledger["trades"].values()), D(0))
    ) - sum(
        (D(t["reserveUsd"]) for t in ledger["trades"].values() if t["exitSession"] != str(day)),
        D(0),
    )


async def heartbeat(scope, desk, native):
    """Audit late postings on the existing supervisor clock when settlement is possible."""
    from app.database import async_session_factory as sessions
    from app.services.pilot_risk_epoch import load
    from app.services.validation_book import account_sample

    async with sessions() as db:
        epoch = await load(db, scope, desk, native)
        if (
            epoch is None
            or not epoch.get("legacyCommissioning")
            and await db.scalar(
                text("""select exists(select from momentum_run_positions
            where scope=:s and account_id=:d and state not in ('ENTRY_SKIPPED','CLOSED'))"""),
                dict(s=scope, d=desk),
            )
        ):
            return
    snap = await account_sample(native)
    if legacy := epoch.get("legacyCommissioning"):
        from datetime import UTC, datetime

        from app.services import auto_ranked_pilot as pilot
        from app.services.protected_commissioning import persist

        async with sessions() as db:
            hold = await pilot.original_hold(db, scope, desk, native)
        snap = await pilot.corroborate(
            sessions, scope, desk, native, snap, lambda: datetime.now(UTC), hold=hold, legacy=legacy
        )
        async with sessions.begin() as db:
            await persist(db, snap["v2Ledger"])
        return
    async with sessions.begin() as db:
        await current(db, scope, desk, native, snap, epoch)
