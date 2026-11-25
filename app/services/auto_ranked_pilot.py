"""AR-001/002/004: narrower entry admission for the existing standing swing path."""

from collections import Counter
from datetime import timedelta
from decimal import Decimal as D
from uuid import UUID

from sqlalchemy import text

from app.brokers import alpaca_paper as paper
from app.brokers.alpaca_paper import stamp
from app.brokers.mechanical_reader import ReceiptReader
from app.research.alt_mom import ET
from app.research.decisions import digest

VERSION = "ALT_MOM_RANKED_AUTO_PAPER_PILOT_V1"  # bracket procedure (including legacy exits)
POLICY = "ISOLATED_RANKED_PAPER_V2"
EXCLUDED = ("AAPL", "AMZN")
# Copied into the canonical, owner-approved grant. No per-entry overrides.
CAPS = dict(
    maxShares=1,
    positionNotional="1000",
    riskPerTrade="10",
    slots=1,
    entriesPerSession=1,
    dailyRealizedLossUsd="25",
)


def size_reason(candidate, caps):
    """One-share feasibility only, after the canonical tick/ATR plan exists."""
    if candidate["symbol"] in EXCLUDED:
        return "PILOT_SYMBOL_EXCLUDED"
    if candidate.get("termsSkip"):
        return candidate["termsSkip"]
    if candidate.get("stop") is None:
        return "ATR_OR_PRICE_PLAN_INVALID"
    limit, stop, fee = (D(candidate[k]) for k in ("limit", "stop", "fee"))
    if limit + fee > D(caps["positionNotional"]):
        return "PILOT_NOTIONAL_PLUS_FEES"
    if limit - stop + fee > D(caps["riskPerTrade"]):
        return "PILOT_STOP_RISK_PLUS_FEES"
    return None


def funnel(rows):
    """Count decisions, not fills. Preserve failed candidates at their original ranks."""
    sized = [r for r in rows if not r.get("termsSkip")]
    return dict(
        ranked=len(rows),
        withEligibleTerms=len(sized),
        allocated=sum(r["units"] > 0 for r in rows),
        skipped=dict(
            Counter(
                r.get("termsSkip") or r.get("reason") or "UNSPECIFIED"
                for r in rows
                if not r["units"]
            )
        ),
    )


def check_plan(p, caps):
    qty = p["units"]
    limit, stop, target, fee = (D(str(p[k])) for k in ("limit", "stop", "target", "feeBoundUsd"))
    if (
        caps != CAPS
        or not p.get("symbol")
        or p["symbol"] in EXCLUDED
        or type(qty) is not int
        or qty != caps["maxShares"]
        or not all(x.is_finite() for x in (limit, stop, target, fee))
        or not 0 < stop < limit < target
        or fee < 0
        or qty * limit + fee > D(caps["positionNotional"])
        or qty * (limit - stop) + fee > D(caps["riskPerTrade"])
    ):
        raise ValueError("AUTO_PAPER_PILOT_SIZE_OR_RISK")


def check_ledger(rows, now, caps, own=None, ledger=None):
    """A working/unknown buy owns the slot; no resume or renewal resets daily history."""
    day = now.astimezone(ET).date()
    realized = D(0)
    for row in rows:
        if own is not None and row["id"] == own:
            continue  # proposed plan itself; protected by the existing single-use write claim
        if row["state"] not in ("ENTRY_SKIPPED", "CLOSED"):
            raise ValueError("AUTO_PAPER_POSITION_SLOT_OCCUPIED")
        if (row["state"] == "CLOSED") != row["claimed"]:
            raise ValueError("AUTO_PAPER_LEDGER_CLAIM_CONFLICT")
        if row["claimed"] and stamp(row["entry_at"]).astimezone(ET).date() == day:
            raise ValueError("AUTO_PAPER_SESSION_ATTEMPT_USED")
        if row["state"] == "CLOSED" and row["claimed"]:
            obs = row["obs"] or {}
            if (
                obs.get("filled") == "0"
                and obs.get("owned") == 0
                and obs.get("workingIds") == []
                and obs.get("executions") == {}
            ):
                continue
            if (
                not obs.get("exitExecutionAt")
                or obs.get("owned") != 0
                or obs.get("workingIds") != []
            ):
                raise ValueError("AUTO_PAPER_REALIZATION_UNKNOWN")
            if stamp(obs["exitExecutionAt"]).astimezone(ET).date() == day:
                if ledger is not None and row["id"] in ledger["trades"]:
                    continue
                if not obs.get("feeEvidenceRef") or obs.get("realizedNetUsd") is None:
                    raise ValueError("AUTO_PAPER_DAILY_NET_UNKNOWN")
                net = D(obs["realizedNetUsd"])
                if not net.is_finite():
                    raise ValueError("AUTO_PAPER_DAILY_NET_UNKNOWN")
                realized += net
    if ledger is not None:
        from app.services.pilot_cost_ledger import loss_headroom

        realized += loss_headroom(ledger, day)
    if realized <= -D(caps["dailyRealizedLossUsd"]):
        raise ValueError("AUTO_PAPER_DAILY_LOSS_CUTOFF")


def spy_chain(ref, approval, entry, protected, flat, *, posted=None):
    """The earlier protected bracket and latest read must identify the same native legs."""

    def legs(obs):
        rows = obs["legs"]
        ids = {role: str(UUID(i)) for i, role, _ in rows}
        if (
            len(rows) != 2
            or set(ids) != {"stop", "limit"}
            or sorted(ids.values()) != obs["checkedChildren"]
            or len({str(UUID(obs["parent"])), *ids.values()}) != 3
        ):
            raise ValueError("SPY_INDEPENDENT_BRACKET_REQUIRED")
        return ids

    cash = entry["terms"].get("cash", approval.get("cash"))
    prior, current = legs(protected), legs(flat)
    link = flat.get("targetReprice")
    same_pair = (
        prior == current
        if not link
        else (
            prior == {"stop": link["stop"], "limit": link["old"]}
            and current == {"stop": link["stop"], "limit": link["new"]}
        )
    )
    if (
        ref != digest(approval)
        or approval["symbol"] != "SPY"
        or entry["client"] != "spy-" + ref[:40]
        or protected["state"] != "PROTECTED"
        or D(protected["owned"]) != 1
        or D(protected["bought"]) != 1
        or flat["parent"] != protected["parent"]
        or not same_pair
        or sorted(x[2] for x in flat["legs"]) not in (["canceled", "filled"], ["expired", "filled"])
        or flat["brokerStatus"] != "filled"
        or flat.get("state") != "FLAT"
        or (flat.get("cashTied") is not True and posted is None)
        or D(flat["owned"]) != 0
        or D(flat["bought"]) != 1
        or len(protected["executions"]) != 1
        or len(flat["executions"]) != 2
        or not protected["executions"].items() <= flat["executions"].items()
        or D(flat["bookedCash"]) != D(cash) + D(flat["gross"]) - (posted or D(0))
    ):
        raise ValueError("SPY_TERMINAL_CASH_RECONCILIATION_REQUIRED")


def check_resolution(events, flat):
    """One resolution can supersede only the held-stop alarm on this exact pair."""
    halt = next((x for x in events if x["event"] == "HALT"), None)
    incidents = [x for x in events if x["event"].startswith("INCIDENT:")]
    if not halt and not incidents:
        return False
    resolution = next((x for x in events if x["event"] == "PROTECTION_ALARM_RESOLVED"), None)
    kids = sorted(x[0] for x in flat["legs"])
    if (
        not halt
        or not resolution
        or not incidents
        or halt["at"] >= resolution["at"]
        or resolution["body"]
        != {"basis": "NATIVE_CONTINGENT_STOP", "parent": flat["parent"], "children": kids}
        or any(
            x["body"] != {"reason": "UNPROTECTED_SPY_POSITION"} or x["at"] >= resolution["at"]
            for x in incidents
        )
    ):
        raise ValueError("PILOT_ENTRY_HALT_UNRESOLVED")
    for x in events:
        r = x["body"]
        if (
            x["event"] == "READ:" + digest(r)
            and halt["at"] < x["at"] <= resolution["at"]
            and r.get("protectionBasis") == "NATIVE_CONTINGENT_STOP"
            and r.get("parent") == flat["parent"]
            and r.get("state") == "PROTECTED"
            and r.get("checkedChildren") == kids
            and r.get("owned") == "1"
            and r.get("cashTied") is True
            and sorted((i, k, v) for i, k, v in r["legs"])
            == sorted((i, k, "new" if k == "limit" else "held") for i, k, _ in flat["legs"])
            and sorted((d["id"], d["type"], d["status"]) for d in r.get("directLegs", []))
            == sorted(tuple(v) for v in r["legs"])
        ):
            return True
    raise ValueError("PILOT_SPY_RESOLUTION_UNCORROBORATED")


async def resolved_alert(db, row):
    events = (
        (
            await db.execute(
                text("""select event,body,at from spy_smoke_events where ref=:r and
       (event in ('HALT','PROTECTION_ALARM_RESOLVED') or event like 'INCIDENT:%'
       or (event like 'READ:%' and body->>'protectionBasis'='NATIVE_CONTINGENT_STOP'))"""),
                {"r": row[0]},
            )
        )
        .mappings()
        .all()
    )
    from app.services.pilot_incidents import matches

    proofs = (
        (
            await db.execute(
                text("""select event,proof,body from pilot_incident_proofs
        where ref=:r and issuer='alt_paper_control'"""),
                {"r": row[0]},
            )
        )
        .mappings()
        .all()
    )
    by_event = {p["event"]: p for p in proofs}
    remaining = []
    historical = row[-1]
    if link := historical.get("targetReprice"):
        # Historical proof describes the original children. Compare against
        # their verified lineage, never against the successor's ID.
        historical = historical | dict(
            checkedChildren=sorted([link["old"], link["stop"]]),
            legs=[[link["old"], "limit", "replaced"], [link["stop"], "stop", "held"]],
        )
    for event in events:
        p = by_event.get(event["event"])
        basis = historical
        if (
            p is not None
            and link
            and p["body"]["witness"]["observation"].get("targetReprice") == link
        ):
            basis = row[-1]
        if p is not None and matches(p, row[0], event, basis, row[1]["native"]):
            continue
        remaining.append(event)
    return digest([row[0], "SPY_HALTED"]) if check_resolution(remaining, historical) else None


async def terminal_row(db, scope, desk, native):
    row = (
        await db.execute(
            text("""select a.ref,a.body,e.body,p.body,f.body from spy_smoke_approval a
        join spy_smoke_events e on e.ref=a.ref and e.event='ENTRY'
        join lateral (select body,at from spy_smoke_events where ref=a.ref and event like 'READ:%'
                      order by at desc,event desc limit 1) f on true
        join lateral (select body from spy_smoke_events where ref=a.ref and event like 'READ:%'
                      and body->>'state'='PROTECTED' and not body ? 'targetReprice'
                      and at>e.at and at<f.at
                      order by at desc,event desc limit 1) p on true
        where a.native=:n and a.issuer='alt_paper_control' and a.body->>'scope'=:s
        and a.body->>'desk'=:d and a.body->>'native'=:n"""),
            dict(n=native, s=scope, d=desk),
        )
    ).one_or_none()
    if not row:
        raise ValueError("SPY_TERMINAL_CASH_RECONCILIATION_REQUIRED")
    if "targetReprice" in row[-1]:
        from app.services.spy_target_reprice import origin, validate_terminal_origin

        validate_terminal_origin(row, await origin(db, row[0]))
    return row


async def terminal(db, scope, desk, native):
    row = await terminal_row(db, scope, desk, native)
    posted = None
    if row[-1].get("state") == "FLAT" and row[-1].get("cashTied") is not True:
        from app.config import settings

        r = (
            await db.execute(
                text("""select t.body,t.ref from pilot_cash_ties t
            join pilot_pending_consents c on c.ref=t.consent where c.native=:n
            and c.scope=:s and c.desk=:d and c.body->>'releaseImage'=:img
            and t.observation=:o and c.body->'riskEpochTerms'->>'accounting'='RECONCILED_PAPER_LEDGER'
            order by t.at desc limit 1"""),
                dict(
                    n=native, s=scope, d=desk, img=settings.PAPER_EXECUTOR_IMAGE, o=digest(row[-1])
                ),
            )
        ).one_or_none()
        if r and digest(r.body) == r.ref:
            posted = D(r.body["trades"][row[0]]["postedUsd"])
            if posted <= 0:
                raise ValueError("POSITIVE_POSTED_COST_REQUIRED")
    spy_chain(*row, posted=posted)
    await resolved_alert(db, row)
    return row


def terminal_incident_basis(legacy, event, obs, receipt_ref, ledger):
    """Extend the incident comparison to the sell only with the immutable terminal partition."""
    smoke = legacy["smoke"]
    legs = {(i, role): status for i, role, status in obs["legs"]}
    trade = ledger["trades"].get(smoke, {}) if ledger else {}
    if (
        event != "READ:" + digest(obs)
        or obs.get("targetReprice")
        or obs["state"] != "FLAT"
        or obs["parent"] != legacy["parent"]
        or obs["brokerStatus"] != "filled"
        or obs["owned"] != "0"
        or obs["bought"] != "1"
        or obs["cashTied"] is not True
        or obs.get("cashBasis") != "ACCOUNT_WIDE_VERIFIED_OWNERSHIP_PARTITION"
        or not ledger
        or receipt_ref != digest(ledger)
        or obs.get("partitionDigest") != receipt_ref
        or ledger["native"] != legacy["account"]
        or ledger["basis"] != "RECONCILED_PAPER_LEDGER"
        or ledger["cashUsd"] != obs["bookedCash"]
        or trade.get("grossUsd") != obs["gross"]
        or not trade.get("exitSession")
        or len(obs["executions"]) != 2
        or not legacy["buyExecutions"].items() <= obs["executions"].items()
        or not obs["executions"].items() <= ledger["fills"].items()
        or len(obs["legs"]) != 2
        or set(legs) != {(legacy["target"], "limit"), (legacy["stop"], "stop")}
        or sorted(legs.values()) not in (["canceled", "filled"], ["expired", "filled"])
        or obs["checkedChildren"] != sorted([legacy["target"], legacy["stop"]])
    ):
        raise ValueError("SPY_TERMINAL_INCIDENT_BASIS_UNVERIFIED")
    return obs


async def superseded_alert(db, scope, desk, native, *, legacy=None):
    """Ignore only the precise alert after proving both terminal and resolution receipts."""
    if not await db.scalar(
        text("""select exists(select 1 from alerts where scope=:s
        and account_id=:d and alert_type='SPY_SMOKE_HALTED' and severity='CRITICAL')"""),
        dict(s=scope, d=desk),
    ):
        return None
    if legacy:
        from app.services.protected_commissioning import contract

        if legacy != await contract(db, scope, desk, native):
            raise ValueError("LEGACY_RECEIPT_CHANGED")
        original = dict(
            parent=legacy["parent"],
            checkedChildren=sorted([legacy["target"], legacy["stop"]]),
            legs=[[legacy["target"], "limit", "new"], [legacy["stop"], "stop", "held"]],
            executions=legacy["buyExecutions"],
        )
        latest = (
            await db.execute(
                text("""select e.event,e.body,l.ref,l.body as ledger
            from spy_smoke_events e left join pilot_cost_receipts l
            on l.ref=e.body->>'partitionDigest' and l.native=:n
            where e.ref=:r and e.event like 'READ:%' order by e.at desc,e.event desc limit 1"""),
                dict(r=legacy["smoke"], n=native),
            )
        ).one_or_none()
        if latest and latest.body.get("state") == "FLAT":
            original = terminal_incident_basis(
                legacy, latest.event, latest.body, latest.ref, latest.ledger
            )
        return await resolved_alert(db, (legacy["smoke"], {"native": native}, original))
    return await resolved_alert(db, await terminal(db, scope, desk, native))


def check_book(snap, native, now, row):
    if (
        snap["native"] != native
        or snap["reconciled"] is not True
        or not now - timedelta(seconds=5) <= snap["start"] <= snap["at"] <= now
        or snap.get("pilotTerminalRef") != receipt(row)
        or snap["orders"]
        or snap["openOrderIds"]
        or any(
            x["symbol"] != "AMZN" or x["side"] != "long" or D(x["qty"]) <= 0
            for x in snap["positions"]
        )
    ):
        raise ValueError("AUTO_PAPER_ACCOUNT_NOT_READY")
    _, approval, entry, _, flat = row
    since = stamp(entry["terms"].get("quoteAt") or approval["quoteAt"])
    sold = next(leg for leg, _, status in flat["legs"] if status == "filled")
    receipts = {}
    gross = D(0)
    sides = []
    for f in snap["activities"]:
        if (
            f.get("symbol") != "SPY"
            or f["activity_type"] != "FILL"
            or stamp(f["transaction_time"]) < since
        ):
            continue
        if (
            f["id"] in receipts
            or (f["side"], f["order_id"]) not in {("buy", flat["parent"]), ("sell", sold)}
            or D(f["qty"]) != 1
            or D(f["price"]) <= 0
        ):
            raise ValueError("SPY_EXECUTION_HISTORY_CHANGED")
        receipts[f["id"]] = digest([f["order_id"], f["qty"], f["price"], f["transaction_time"]])
        sides.append(f["side"])
        gross += D(f["price"]) * (1 if f["side"] == "sell" else -1)
    if (
        sorted(sides) != ["buy", "sell"]
        or receipts != flat["executions"]
        or gross != D(flat["gross"])
    ):
        raise ValueError("SPY_EXECUTION_HISTORY_CHANGED")


def verify_native(row, parent, direct, old=None):
    _, approval, entry, _, flat = row
    terms = approval | entry["terms"]
    link = flat.get("targetReprice")
    if link:
        if (
            not old
            or old["id"] != link["old"]
            or old["status"] != "replaced"
            or old.get("replaced_by") != link["new"]
            or old.get("replaces")
            or old["symbol"] != "SPY"
            or old["asset_id"] != terms["asset"]
            or old["side"] != "sell"
            or old["type"] != "limit"
            or D(old["limit_price"]) != D(terms["target"])
            or D(old["qty"]) != 1
            or D(old["filled_qty"]) != 0
        ):
            raise ValueError("REPRICE_PREDECESSOR_CHANGED")
        terms = terms | {"target": link["limit"]}
    if (
        not parent
        or parent.get("client_order_id") != entry["client"]
        or parent["id"] != flat["parent"]
    ):
        raise ValueError("SPY_PARENT_CHANGED")
    kids = parent.get("legs") or []
    expected = {i: (role, status) for i, role, status in flat["legs"]}
    if (
        len(kids) != 2
        or len(direct) != 2
        or {k["id"] for k in kids} != set(expected)
        or {k["id"] for k in direct} != set(expected)
        or parent["status"] != "filled"
        or parent["order_class"] != "bracket"
        or parent["side"] != "buy"
        or parent["type"] != "limit"
        or D(parent["limit_price"]) != D(terms["limit"])
    ):
        raise ValueError("SPY_BRACKET_CHANGED")
    for r in [parent, *kids, *direct]:
        if (
            r["symbol"] != "SPY"
            or r["asset_id"] != terms["asset"]
            or D(r["qty"]) != 1
            or r["time_in_force"] != "gtc"
            or r["extended_hours"] is not False
            or r.get("replaced_by")
            or (
                r.get("replaces") != link["old"] or r["client_order_id"] != link["client"]
                if link and r["id"] == link["new"]
                else bool(r.get("replaces"))
            )
            or D(r["filled_qty"]) != int(r["status"] == "filled")
        ):
            raise ValueError("SPY_ORDER_CHANGED")
        if r is not parent and (
            expected[r["id"]] != (r["type"], r["status"])
            or r.get("parent_order_id", parent["id"]) != parent["id"]
            or r.get("legs")
            or r["side"] != "sell"
            or (r["type"] == "limit" and D(r["limit_price"]) != D(terms["target"]))
            or (
                r["type"] == "stop"
                and (D(r["stop_price"]) != D(terms["stop"]) or r.get("limit_price") is not None)
            )
        ):
            raise ValueError("SPY_CHILD_CHANGED")


async def corroborate(
    sessions, scope, desk, native, snap, clock, *, hold=None, legacy=None, own=None
):
    """Paper GETs outside the DB transaction. Tie independent orders to the same fresh book."""
    if legacy:
        from app.services.protected_commissioning import account_partition

        r = ReceiptReader()
        try:
            async with sessions() as db:
                return snap | await account_partition(db, legacy, hold, snap, r, clock, own=own)
        finally:
            await r.close()
    async with sessions() as db:
        row = await terminal(db, scope, desk, native)
    reader = ReceiptReader()
    try:
        paper.check_identity(await reader("/account"), native)
        if hold is not None:
            if hold["account"] != native or await reader.parent(hold["client"]) is not None:
                raise ValueError("HISTORICAL_AAPL_ORDER_IDENTIFIED")
            if any(
                x.get("symbol") == "AAPL"
                and x.get("activity_type") == "FILL"
                and stamp(x["transaction_time"]) >= stamp(hold["entryFrom"])
                for x in snap["activities"]
            ):
                raise ValueError("HISTORICAL_AAPL_EXECUTION_IDENTIFIED")
            snap = snap | {"checkedHistoricalHold": digest(hold)}
        parent = await reader.parent(row[2]["client"])
        direct = [await reader.order(i) for i in row[-1]["checkedChildren"]]
        old = (
            await reader.order(row[-1]["targetReprice"]["old"])
            if "targetReprice" in row[-1]
            else None
        )
        paper.check_identity(await reader("/account"), native)
    finally:
        await reader.close()
    verify_native(row, parent, direct, old)
    snap = snap | {"pilotTerminalRef": receipt(row)}
    check_book(snap, native, clock(), row)
    return snap


async def admission(
    db, scope, desk, native, now, caps, own=None, *, snap, hold=None, forward=False, legacy=None
):
    if caps != CAPS:
        raise ValueError("AUTO_PAPER_POLICY_CHANGED")
    row = None if legacy else await terminal(db, scope, desk, native)
    if legacy:
        if (
            snap.get("ownerPartitionRef") != digest(legacy)
            or hold is None
            or snap["native"] != native
            or not now - timedelta(seconds=5) <= snap["start"] <= snap["at"] <= now
        ):
            raise ValueError("FRESH_PROTECTED_PARTITION_REQUIRED")
        if snap["rankedOutstanding"]:
            raise ValueError("AUTO_PAPER_POSITION_SLOT_OCCUPIED")
    else:
        check_book(snap, native, now, row)
    # Absence, revocation and even BROKER_ORDER_IDENTIFIED alone cannot release
    # the original cash/risk reservation. A missing receipt consumes the sole slot.
    original = legacy["originalTicket"] if legacy else row[1]["original"]
    if hold is not None:
        if (
            not native.endswith("7e7f")
            or hold != await original_hold(db, scope, desk, native)
            or hold["ticket"] != original
            or snap.get("checkedHistoricalHold") != digest(hold)
            or not legacy
            and [(x["symbol"], x["side"], D(x["qty"])) for x in snap["positions"]]
            != [("AMZN", "long", D(74))]
            or D(snap["availableCash"]) < D(hold["combinedCashCapUsd"])
        ):
            raise ValueError("HISTORICAL_AAPL_RESERVATION_NOT_QUALIFIED")
    elif not await db.scalar(
        text("""select exists(select 1 from standing_probes p join
        paper_validation_handoff_status h on h.id=p.ticket
        join lateral (select body from standing_probe_samples s where s.ticket=p.ticket
                      order by seq desc limit 1) last on true
        where p.native=:n and h.scope=:s and h.desk=:d and p.ticket=:i
        and h.handoff_status='BROKER_ORDER_IDENTIFIED'
        and last.body->>'state' in ('CLOSED_RECONCILED','FLAT_FEES_PENDING','NO_FILL')
        and last.body->'brokerProof'->>'client'=h.client_id
        and last.body->'brokerProof'->>'ticket'=p.ticket
        and last.body->'brokerProof'->>'account'=p.native
        and exists(select 1 from paper_validation_order_reads r where r.ticket=p.ticket
          and r.body->>'client'=h.client_id
          and r.body->>'parent'=last.body->'brokerProof'->>'parent')
        and not exists(select 1 from paper_validation_order_reads r where r.ticket=p.ticket
          and r.body->>'client'=h.client_id and r.body ? 'parent'
          and r.body->>'parent' is distinct from (last.body->'brokerProof'->>'parent'))
        and last.body->'brokerProof'->'openIds'='[]'::jsonb)"""),
        dict(n=native, s=scope, d=desk, i=original),
    ):
        raise ValueError("AAPL_UNKNOWN_RESERVES_POSITION_SLOT")
    rows = (
        (
            await db.execute(
                text("""select p.id,p.state,p.observation as obs,
        p.terms->'plan'->>'entryAt' as entry_at, exists(select 1 from momentum_writes w
        where w.position_id=p.id and w.command->>'kind'='ENTRY') as claimed
        from momentum_run_positions p join accounts a on a.id=p.account_id
        where a.broker_account_ref=:n"""),
                {"n": native},
            )
        )
        .mappings()
        .all()
    )
    ledger = None
    if legacy:
        ledger = snap["v2Ledger"]
        if forward:
            from app.services.protected_commissioning import persist

            await persist(db, ledger)
    elif forward:
        from app.services import pilot_cost_ledger, pilot_risk_epoch

        epoch = await pilot_risk_epoch.load(db, scope, desk, native)
        if not epoch:
            raise ValueError("FORWARD_EPOCH_REQUIRED")
        ledger = await pilot_cost_ledger.current(db, scope, desk, native, snap, epoch)
        snap["v2Ledger"] = ledger
    check_ledger(rows, now, caps, own, ledger)
    return digest(legacy) if legacy else receipt(row)


def receipt(row):
    return digest([POLICY, row[0], row[-1]])


def reserve_terms(ticket, client, terms):
    """One contingent AAPL buy, not a fill and not a ranked position."""
    o = terms["order"]
    if (
        ticket != digest(terms)
        or client != "pv-" + ticket[:40]
        or o["symbol"] != "AAPL"
        or o["qty"] != 1
        or o["kind"] != "MECHANICAL"
        or o["side"] != "buy"
        or o["orderClass"] != "bracket"
    ):
        raise ValueError("HISTORICAL_RESERVATION_BINDING_CHANGED")
    limit, stop, fee = (D(o[k]) for k in ("limit", "stop", "feeBound"))
    if not all(v.is_finite() for v in (limit, stop, fee)) or not 0 < stop < limit or fee < 0:
        raise ValueError("HISTORICAL_RESERVATION_INVALID")
    return dict(
        ticket=ticket,
        client=client,
        account=terms["native"],
        entryFrom=o["validFrom"],
        historicalShares=1,
        pilotSlots=1,
        maxCombinedShares=2,
        limitUsd=str(limit),
        stopUsd=str(stop),
        feeReserveUsd=str(fee),
        cashHoldUsd=str(limit + fee),
        plannedRiskHoldUsd=str(limit - stop + fee),
        combinedNotionalCapUsd=str(limit + D(CAPS["positionNotional"])),
        combinedCashCapUsd=str(limit + fee + D(CAPS["positionNotional"])),
        combinedPlannedRiskCapUsd=str(limit - stop + fee + D(CAPS["riskPerTrade"])),
    )


async def original_hold(db, scope, desk, native):
    result = (
        await db.execute(
            text("""select t.id,t.client_id,t.terms from standing_probes p
        join paper_validation_tickets t on t.id=p.ticket join standing_grants g on g.id=p.grant_id
        join paper_validation_handoff_status h on h.id=t.id
        where p.native=:n and g.native=:n and t.scope=:s and t.desk=:d and g.id=t.activation
        and g.term='DATED_MECHANICAL_PREFLIGHT_V1' and h.handoff_status='UNKNOWN_IN_FLIGHT'"""),
            dict(n=native, s=scope, d=desk),
        )
    ).one_or_none()
    if not result or result[2]["native"] != native:
        raise ValueError("HISTORICAL_RESERVATION_REQUIRED")
    return reserve_terms(*result)


def budget(hold, plan, available, other_cash=D(0), other_risk=D(0)):
    check_plan(plan, CAPS)
    cost = D(plan["limit"]) + D(plan["feeBoundUsd"])
    risk = D(plan["limit"]) - D(plan["stop"]) + D(plan["feeBoundUsd"])
    if (
        min(other_cash, other_risk) < 0
        or cost + D(hold["cashHoldUsd"]) + other_cash
        > min(D(available), D(hold["combinedCashCapUsd"]))
        or risk + D(hold["plannedRiskHoldUsd"]) + other_risk > D(hold["combinedPlannedRiskCapUsd"])
    ):
        raise ValueError("AUTO_PAPER_COMBINED_CAPACITY")
