"""AR-002/004: consume private underwriting receipts for a published rules-only signal."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

from sqlalchemy import select
from app.config import settings
from app.models.day_review import DayPreflight
from app.models.strategy import StrategyActivation
from app.models.ticket import Ticket
from app.research import day_breakout
from app.services import day_execution, sec_qualification, strategy_agent, ticket_service as ts
from app.services.grant_budget import GrantReference, verify_charge


async def inputs(db, user, account_id, sid):
    from app.services.activations import grant_state

    a = await db.scalar(
        select(StrategyActivation)
        .where(
            StrategyActivation.scope == user.scope,
            StrategyActivation.actor == user.id,
            StrategyActivation.account_id == account_id,
            StrategyActivation.mode == "PAPER",
            StrategyActivation.version == day_breakout.VERSION,
        )
        .with_for_update()
    )
    if not a or not a.active:
        ts.deny("ACTIVATION_PAUSED")
    run = await db.scalar(strategy_agent.run_query(a).limit(1))
    h = ((run.baseline.get("rulesHandoffs") or {}).get(sid) or {}).get("terms") if run else None
    if not h:
        ts.deny("DAY_PUBLISHED_HANDOFF_REQUIRED")
    now = datetime.now(UTC)
    if now >= datetime.fromisoformat(h["entryExpiresAt"]):
        ts.deny("SIGNAL_EXPIRED")
    release = await sec_qualification.require(db, user.scope, a.version)
    if (
        grant_state(a, now) != "QUALIFICATION_REQUIRED"
        or a.requested_limits.get("entryApproval") not in {"OWNER_REVIEW", "DAY_SESSION_AUTO_V1"}
        or a.requested_limits.get("timedExitPolicy")
        or a.requested_limits.get("protectionPolicy") != "POST_FILL_GTC_V1"
    ):
        ts.deny("DAY_OWNER_REVIEW_REQUIRED")
    p = await db.get(DayPreflight, (run.id, sid))
    if not p:
        ts.deny("DAY_FUNDED_PREFLIGHT_REQUIRED")
    v = p.terms
    from app.services.paper_balance import DAY_POLICY

    if a.requested_limits.get("fundingBasis") == DAY_POLICY:
        f = v.get("paperFunding") or {}
        from app.models.account import Account

        acct = await db.get(Account, account_id)
        if (
            not acct
            or f.get("basis") != DAY_POLICY
            or f.get("settlement") != "UNKNOWN"
            or f.get("account") != acct.broker_account_ref
            or f.get("riskId") != p.risk_id
            or now >= datetime.fromisoformat(v["accountingExpiresAt"])
        ):
            ts.deny("DAY_NATIVE_BALANCE_REQUIRED")
    elif "paperFunding" in v:
        ts.deny("DAY_FUNDING_BASIS_MISMATCH")
    elif settings.ENVIRONMENT == "paper" or "accountEvidenceDigest" in v:
        from app.services.day_account_source import ENROLLED
        from app.models.account import Account

        en = ENROLLED.get((user.scope, account_id))
        acct = await db.get(Account, account_id)
        if (
            not en
            or not acct
            or en.broker_account != acct.broker_account_ref
            or en.review_ref != v.get("accountingReviewRef")
            or not v.get("accountEvidenceDigest")
            or not v.get("accountingExpiresAt")
            or now >= min(en.expires, datetime.fromisoformat(v["accountingExpiresAt"]))
        ):
            ts.deny("DAY_ACCOUNT_SOURCE_REQUIRED")
    if any(
        v.get(k) != n
        for k, n in dict(
            scope=user.scope,
            accountId=account_id,
            revision=a.revision,
            grantDigest=a.signed_grant["digest"],
            termsDigest=h["termsDigest"],
            assetId=h["instrumentId"],
            qualificationDigest=release.report_digest,
        ).items()
    ):
        ts.deny("DAY_PREFLIGHT_BINDING_MISMATCH")
    return a, run, h, p, release


async def prepare(db, user, account_id, sid, *, read_only=False, scheduled=False):
    from app.services.funded_issuer import issue, Quote
    from app.services.strategy_review import review_terms

    if await ts.locked_gate(db, user.scope) != "OPEN":
        ts.deny("TRADING_GATE_CLOSED")
    a, run, h, p, release = await inputs(db, user, account_id, sid)
    if a.requested_limits.get("entryApproval") == "DAY_SESSION_AUTO_V1" and not (
        read_only or scheduled
    ):
        ts.deny("SESSION_WORKER_OWNS_ENTRY")
    v = p.terms
    from app.models.ticket import TicketLeg

    existing = await db.scalar(
        select(Ticket)
        .join(TicketLeg)
        .where(
            Ticket.scope == user.scope,
            Ticket.signal_id == sid,
            Ticket.strategy_version == a.version,
            TicketLeg.account_id == account_id,
        )
    )
    if existing:
        if existing.day_candidate != h or existing.qualification_digest != release.report_digest:
            ts.deny("DAY_TICKET_BINDING_CHANGED")
        return await review_terms(db, user, account_id, sid, existing)
    if read_only:
        ts.deny("AWAITING_FUNDED_TICKET")
    try:
        observed = datetime.fromisoformat(v["observedAt"])
        qtime = datetime.fromisoformat(v["quoteAt"])
        op, close = day_breakout.windows(run.slot.date())[-1]
        if not (
            op <= observed <= qtime <= datetime.now(UTC) < qtime + timedelta(seconds=10)
            and close == datetime.fromisoformat(h["sessionClose"])
            and v["feed"] == "iex"
            and v["fundingRef"]
            and v["positionRef"]
            and v["feeRef"]
            and v["sectorRef"]
            and v["quoteRef"]
            and D(v["feeUsd"]) > 0
        ):
            ts.deny("DAY_PREFLIGHT_INVALID")
        # Private underwriter snapshot includes independently reconciled account-wide positions.
        from app.services.paper_balance import check_concentration

        check_concentration(dict(equity=v["equityUsd"]), v["positions"])
        if any(row["asset_id"] == h["instrumentId"] for row in v["positions"]):
            ts.deny("DAY_EXISTING_TARGET_POSITION")
        if v["openTargetOrders"] != []:
            ts.deny("DAY_COMPETING_ORDER")
        from app.models.risk import RiskSnapshot

        risk = await db.get(RiskSnapshot, p.risk_id)
        from app.research.decisions import digest

        if (
            not risk
            or (digest(v["paperFunding"]) if "paperFunding" in v else risk.funding_evidence_ref)
            != v["fundingRef"]
            or risk.equity_usd != D(v["equityUsd"])
            or risk.gross_exposure_usd != sum(abs(D(row["market_value"])) for row in v["positions"])
        ):
            ts.deny("DAY_ACCOUNT_EVIDENCE_MISMATCH")
        q = Quote(
            h["instrumentId"],
            qtime,
            op,
            close,
            D(v["ask"]),
            D(v["bid"]),
            D(v["ask"]),
            v["quoteRef"],
        )
        ticket = await issue(
            db,
            user,
            signal_id=sid,
            account_id=account_id,
            risk_id=p.risk_id,
            sector=v["sector"],
            fee=D(v["feeUsd"]),
            observed_at=observed,
            expires_at=min(
                datetime.fromisoformat(h["entryExpiresAt"]),
                release.expires_at,
                datetime.fromisoformat(v.get("accountingExpiresAt", h["entryExpiresAt"])),
            ),
            policy_id=day_execution.PROFILE,
            quote=q,
            grant_ref=GrantReference(a.id, a.revision, sid, run.id, sid),
            day_inputs=(p, h, release),
        )
    except (IndexError, KeyError, TypeError, ValueError, ArithmeticError):
        ts.deny("DAY_PREFLIGHT_INVALID")
    return await review_terms(db, user, account_id, sid, ticket)


async def before_placement(db, t, legs, actor, bounded_grant):
    from app.services import day_gateway, postfill_engine

    if len(legs) != 1:
        ts.deny("EXACT_DAY_APPROVAL_REQUIRED")
    a = await verify_charge(db, t, legs[0])
    release = await sec_qualification.require(db, t.scope, t.strategy_version)
    if (
        not a
        or a.actor != actor
        or t.qualification_digest != release.report_digest
        or a.requested_limits.get("entryApproval")
        != ("DAY_SESSION_AUTO_V1" if bounded_grant else "OWNER_REVIEW")
    ):
        ts.deny("DAY_OWNER_REVIEW_REQUIRED")
    if bounded_grant:
        from datetime import date
        from app.services import strategy_agent

        window = day_breakout.windows(date.fromisoformat(a.requested_limits["sessionDate"]))
        latest = await db.scalar(strategy_agent.run_query(a).limit(1))
        if (
            not latest
            or latest.id != t.day_candidate["runId"]
            or not window
            or not window[-1][0] <= datetime.now(UTC) < t.expires_at
            or not datetime.fromisoformat(t.day_candidate["exitTargetAt"])
            < datetime.fromisoformat(a.requested_limits["expiresAt"])
            <= window[-1][1]
            or window[-1][1] != datetime.fromisoformat(t.day_candidate["sessionClose"])
        ):
            ts.deny("DAY_SESSION_AUTHORITY_MISMATCH")
    e = SimpleNamespace(
        scope=t.scope,
        leg_id=legs[0].id,
        terms=postfill_engine.frozen_entry(t, legs[0], actor, a.signed_grant["digest"]),
    )
    if not await day_gateway.qualified_day_endorsement(db, e, t, a):
        ts.deny("DAY_GATEWAY_ENDORSEMENT_REQUIRED")
