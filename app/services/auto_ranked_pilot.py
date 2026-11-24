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


def check_ledger(rows, now, caps, own=None):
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
                if not obs.get("feeEvidenceRef") or obs.get("realizedNetUsd") is None:
                    raise ValueError("AUTO_PAPER_DAILY_NET_UNKNOWN")
                net = D(obs["realizedNetUsd"])
                if not net.is_finite():
                    raise ValueError("AUTO_PAPER_DAILY_NET_UNKNOWN")
                realized += net
    if realized <= -D(caps["dailyRealizedLossUsd"]):
        raise ValueError("AUTO_PAPER_DAILY_LOSS_CUTOFF")


def spy_chain(ref, approval, entry, protected, flat):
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
    if (
        ref != digest(approval)
        or approval["symbol"] != "SPY"
        or entry["client"] != "spy-" + ref[:40]
        or protected["state"] != "PROTECTED"
        or D(protected["owned"]) != 1
        or D(protected["bought"]) != 1
        or flat["parent"] != protected["parent"]
        or legs(flat) != legs(protected)
        or sorted(x[2] for x in flat["legs"]) not in (["canceled", "filled"], ["expired", "filled"])
        or flat["brokerStatus"] != "filled"
        or flat.get("state") != "FLAT"
        or flat.get("cashTied") is not True
        or D(flat["owned"]) != 0
        or D(flat["bought"]) != 1
        or len(protected["executions"]) != 1
        or len(flat["executions"]) != 2
        or not protected["executions"].items() <= flat["executions"].items()
        or D(flat["bookedCash"]) != D(cash) + D(flat["gross"])
    ):
        raise ValueError("SPY_TERMINAL_CASH_RECONCILIATION_REQUIRED")


async def terminal(db, scope, desk, native):
    if await db.scalar(
        text("""select exists(select 1 from spy_smoke_events e
        join spy_smoke_approval a using(ref) where a.native=:n and e.event='HALT')"""),
        dict(n=native),
    ):
        raise ValueError("PILOT_ENTRY_HALT_UNRESOLVED")
    row = (
        await db.execute(
            text("""select a.ref,a.body,e.body,p.body,f.body from spy_smoke_approval a
        join spy_smoke_events e on e.ref=a.ref and e.event='ENTRY'
        join lateral (select body,at from spy_smoke_events where ref=a.ref and event like 'READ:%'
                      order by at desc,event desc limit 1) f on true
        join lateral (select body from spy_smoke_events where ref=a.ref and event like 'READ:%'
                      and body->>'state'='PROTECTED' and at>e.at and at<f.at
                      order by at desc,event desc limit 1) p on true
        where a.native=:n and a.issuer='alt_paper_control' and a.body->>'scope'=:s
        and a.body->>'desk'=:d and a.body->>'native'=:n"""),
            dict(n=native, s=scope, d=desk),
        )
    ).one_or_none()
    if not row:
        raise ValueError("SPY_TERMINAL_CASH_RECONCILIATION_REQUIRED")
    spy_chain(*row)
    return row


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


def verify_native(row, parent, direct):
    _, approval, entry, _, flat = row
    terms = approval | entry["terms"]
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
            or r.get("replaces")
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


async def corroborate(sessions, scope, desk, native, snap, clock):
    """Paper GETs outside the DB transaction. Tie independent orders to the same fresh book."""
    async with sessions() as db:
        row = await terminal(db, scope, desk, native)
    reader = ReceiptReader()
    try:
        paper.check_identity(await reader("/account"), native)
        parent = await reader.parent(row[2]["client"])
        direct = [await reader.order(i) for i in row[-1]["checkedChildren"]]
        paper.check_identity(await reader("/account"), native)
    finally:
        await reader.close()
    verify_native(row, parent, direct)
    snap = snap | {"pilotTerminalRef": receipt(row)}
    check_book(snap, native, clock(), row)
    return snap


async def admission(db, scope, desk, native, now, caps, own=None, *, snap):
    if caps != CAPS:
        raise ValueError("AUTO_PAPER_POLICY_CHANGED")
    row = await terminal(db, scope, desk, native)
    check_book(snap, native, now, row)
    # Absence, revocation and even BROKER_ORDER_IDENTIFIED alone cannot release
    # the original cash/risk reservation. A missing receipt consumes the sole slot.
    original = row[1]["original"]
    if not await db.scalar(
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
    check_ledger(rows, now, caps, own)
    return receipt(row)


def receipt(row):
    return digest([POLICY, row[0], row[-1]])
