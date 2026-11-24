"""AR-001/002/004: narrower entry admission for the existing standing swing path."""

from decimal import Decimal as D
from collections import Counter

from sqlalchemy import text

from app.brokers.alpaca_paper import stamp
from app.research.alt_mom import ET

VERSION = "ALT_MOM_RANKED_AUTO_PAPER_PILOT_V1"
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


async def admission(db, native, now, caps, own=None):
    if caps != CAPS:
        raise ValueError("AUTO_PAPER_POLICY_CHANGED")
    # A SPY fill/protection receipt cannot substitute for a flat cash-tied
    # terminal receipt. The original halt and standing validation gates also apply.
    flat = await db.scalar(
        text("""select o.body from spy_smoke_approval a
        join lateral (select body from spy_smoke_events e where e.ref=a.ref and e.event like 'READ:%'
                      order by at desc limit 1) o on true
        where a.native=:n and a.issuer='alt_paper_control' and exists
          (select 1 from spy_smoke_events e where e.ref=a.ref and e.event='ENTRY')
          and exists(select 1 from spy_smoke_events e where e.ref=a.ref and e.body->>'state'='PROTECTED')"""),
        {"n": native},
    )
    if (
        not flat
        or flat.get("state") != "FLAT"
        or flat.get("cashTied") is not True
        or D(flat["owned"]) != 0
        or D(flat["bought"]) != 1
    ):
        raise ValueError("SPY_TERMINAL_CASH_RECONCILIATION_REQUIRED")
    if await db.scalar(
        text("""select exists(select 1 from standing_probes p join
        paper_validation_handoff_status h on h.id=p.ticket where p.native=:n and h.handoff_status='UNKNOWN_IN_FLIGHT')"""),
        {"n": native},
    ):
        raise ValueError("AAPL_UNKNOWN_RESERVES_POSITION_SLOT")
    rows = (
        (
            await db.execute(
                text("""select p.id,p.state,p.observation as obs,
        p.terms->'plan'->>'entryAt' as entry_at, exists(select 1 from momentum_writes w
        where w.position_id=p.id and w.command->>'kind'='ENTRY') as claimed
        from momentum_run_positions p join accounts a on a.id=p.account_id where a.broker_account_ref=:n"""),
                {"n": native},
            )
        )
        .mappings()
        .all()
    )
    check_ledger(rows, now, caps, own)
