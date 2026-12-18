"""AR-005/H1/H3: statement-based comparison, transactionally separate from execution."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from decimal import localcontext
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.config import settings
from app.models.account import Account, SourceDocument
from app.models.activity import ActivityEvent
from app.models.book_snapshot import BookSnapshot, ImportTerms
from app.models.rebalance import WealthDecision
from app.models.risk import Reservation
from app.research.decisions import Balance, Household, digest, household, text
from app.services import desk_household, plan_service
from app.services.audit import append_audit_event
from app.services.statement_intake import Amount


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    snapshotId: str
    mandateId: str
    mandateRevision: int = Field(strict=True, ge=1)


class StatementPlanning(BaseModel):
    """Explicit participant statement assumptions, never a broker capability."""

    model_config = ConfigDict(extra="forbid")
    availableCashUsd: Amount
    centDenominatedNoFeeFunds: dict[str, str]


def scoped(user):
    return select(WealthDecision).where(
        WealthDecision.scope == user.scope,
        WealthDecision.actor == user.id,
        WealthDecision.mode == settings.TRADING_MODE.value,
    )


async def get(db, user, identifier):
    row = await db.scalar(scoped(user).where(WealthDecision.id == identifier))
    if row is None:
        raise HTTPException(404, {"error": "WEALTH_DECISION_NOT_FOUND"})
    return row.record


async def basis(db, user, mandate):
    ids = sorted(mandate.desk_terms["accountIds"])
    rows = (
        await db.execute(
            select(Account, BookSnapshot, ImportTerms, SourceDocument)
            .select_from(Account)
            .outerjoin(
                BookSnapshot,
                (BookSnapshot.account_id == Account.id)
                & (BookSnapshot.scope == user.scope)
                & BookSnapshot.matched.is_(True)
                & BookSnapshot.superseded_by.is_(None),
            )
            .outerjoin(ImportTerms, ImportTerms.id == BookSnapshot.id)
            .outerjoin(
                SourceDocument,
                (SourceDocument.id == ImportTerms.source_ref)
                & (SourceDocument.account_id == Account.id),
            )
            .where(Account.scope == user.scope, Account.id.in_(ids))
            .order_by(Account.id)
        )
    ).all()
    reserves = (
        await db.scalars(
            select(Reservation)
            .where(
                Reservation.scope == user.scope,
                Reservation.account_id.in_(ids),
                Reservation.status == "ACTIVE",
            )
            .order_by(Reservation.id)
        )
    ).all()
    fingerprint = digest(
        [
            mandate.id,
            mandate.revision,
            ids,
            [
                (
                    a.id,
                    a.disconnected_at is not None,
                    s.id if s else None,
                    doc.digest if doc else None,
                )
                for a, s, _, doc in rows
            ],
            [(r.id, str(r.reserved_usd), str(r.fee_usd)) for r in reserves],
        ]
    )
    return rows, reserves, fingerprint


async def current(db, user, record):
    m = await plan_service.get_latest_mandate(db, user.scope)
    if not m or not m.desk_terms or m.id != record["mandateId"]:
        return False
    return (await basis(db, user, m))[2] == record["basisDigest"] and datetime.now(
        UTC
    ) < datetime.fromisoformat(record["plan"]["expiresAt"])


async def compare(db, user, request):  # noqa: C901 — refactor debt (split this function)
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended("mandate:" + user.scope, 0)))
    )
    m = await plan_service.get_latest_mandate(db, user.scope)
    if (
        not m
        or not m.desk_terms
        or m.id != request.mandateId
        or m.revision != request.mandateRevision
    ):
        raise HTTPException(409, {"error": "MANDATE_REVISION_CHANGED"})
    # Match the source snapshot the desk actually reviewed.
    await db.execute(
        select(Account.id).where(Account.scope == user.scope).order_by(Account.id).with_for_update()
    )
    book = await desk_household.household(db, user.scope)
    if book["snapshotId"] != request.snapshotId:
        raise HTTPException(409, {"error": "HOUSEHOLD_SNAPSHOT_CHANGED"})
    rows, reserves, fp = await basis(db, user, m)
    targets = m.desk_terms["targetWeights"]
    now = datetime.now(UTC)
    expires = now + timedelta(minutes=settings.WEALTH_COMPARISON_TTL_MINUTES)
    gaps = []
    balances = []
    iras = []
    refs = []
    eligible = {}
    if set(m.desk_terms["accountIds"]) != {a.id for a, *_ in rows}:
        gaps.append("MANDATE_ACCOUNT_UNAVAILABLE")
    with localcontext() as ctx:
        ctx.prec = 90
        for a, s, t, doc in rows:
            if not s or not t or not doc or a.disconnected_at:
                gaps.append("ACCOUNT_STATEMENT_REQUIRED")
                continue
            refs.append(t.source_ref)
            if s.as_of_utc > now or now - s.as_of_utc > timedelta(
                days=settings.HOLDING_STALENESS_WARNING_DAYS
            ):
                gaps.append("FRESH_STATEMENT_REQUIRED")
            else:
                expires = min(
                    expires, s.as_of_utc + timedelta(days=settings.HOLDING_STALENESS_WARNING_DAYS)
                )
            for item in t.rows:
                asset = item["classification"]
                value = item["market_value"]
                if asset not in {"EQUITY", "BOND", "CASH"} and D(value):
                    gaps.append("UNCLASSIFIED_HOLDING")
                balances.append(
                    Balance(
                        account=a.id,
                        asset=asset if asset in {"EQUITY", "BOND", "CASH"} else "UNKNOWN",
                        value=value,
                    )
                )
            if a.type in {"IRA_ROTH", "IRA_TRADITIONAL"}:
                iras.append(a.id)
                try:
                    facts = StatementPlanning.model_validate(json.loads(doc.content)["iraPlanning"])
                except (TypeError, ValueError, KeyError):
                    continue
                cash = sum(
                    (D(b.value) for b in balances if b.account == a.id and b.asset == "CASH"), D(0)
                )
                if D(facts.availableCashUsd) > cash:
                    gaps.append("CASH_CONTROL_MISMATCH")
                    continue
                holds = [r for r in reserves if r.account_id == a.id]
                if any(r.fee_usd is None for r in holds):
                    gaps.append("COMMITMENT_COVERAGE_REQUIRED")
                    continue
                reserved = (
                    cash
                    - D(facts.availableCashUsd)
                    + D(m.desk_terms["cashReserveUsd"])
                    + sum(r.reserved_usd + r.fee_usd for r in holds)
                )
                eligible[a.id] = (reserved, facts.centDenominatedNoFeeFunds, t.source_ref)
        if len(iras) != 1:
            gaps.append("SINGLE_FUNDING_IRA_REQUIRED")
        elif iras[0] not in eligible:
            gaps.append("IRA_CASH_AND_MENU_EVIDENCE_REQUIRED")
        if set(targets) != {"EQUITY", "BOND", "CASH"}:
            gaps.append("UNSUPPORTED_TARGET_CLASSES")
        result = {}
        if not gaps:
            ira = iras[0]
            reserved, menu, _ = eligible[ira]
            if not all(k in {"EQUITY", "BOND"} and 0 < len(v) <= 128 for k, v in menu.items()):
                gaps.append("INVALID_IRA_MENU")
            else:
                result = household(
                    Household(
                        kind="HOUSEHOLD",
                        asOf=now,
                        snapshotRef=request.snapshotId,
                        mandateRef=m.id,
                        balances=balances,
                        targets=targets,
                        fundingIra=ira,
                        reservedCash=text(reserved),
                        menu=menu,
                    )
                )
                gaps.extend(result.get("reasons", []))
        out = result.get("outcome", "BLOCKED")
        ident = str(uuid4())
        legs = [
            dict(
                legId=f"{ident}:{i}",
                accountId=l["account"],
                instrumentId=l["fund"],
                method="MANUAL",
                side="BUY",
                units=None,
                valueUsd=l["exchangeUsd"],
                priceBoundUsd=None,
                lotIds=[],
                evidenceRefs=[eligible[l["account"]][2]],
            )
            for i, l in enumerate(result.get("legs", []), 1)  # noqa: E741
        ]
        plan = dict(
            planId=ident,
            revision=1,
            snapshotId=request.snapshotId,
            mandateVersion=str(m.revision),
            mode=settings.TRADING_MODE.value,
            feasible=not gaps,
            reasonCodes=sorted(set(gaps)) or [out, "STATEMENT_SCENARIO_ONLY"],
            legs=legs,
            intendedWeights=targets,
            residualPp="0" if not gaps else None,
            taxableSalesUsd="0",
            estimatedGainUsd=None if gaps else "0",
            expiresAt=expires.isoformat(),
        )
    plan["manifestDigest"] = digest([plan, fp])
    record = dict(
        plan=plan,
        basisDigest=fp,
        mandateId=m.id,
        asOf=now.isoformat(),
        evidenceRefs=refs,
        accountIds=sorted(m.desk_terms["accountIds"]),
        beforeUsd=result.get("beforeUsd"),
        afterUsd=result.get("afterUsd"),
        outcome=out,
    )
    db.add(
        WealthDecision(
            id=ident,
            scope=user.scope,
            mode=settings.TRADING_MODE.value,
            actor=user.id,
            record=record,
        )
    )
    db.add(
        ActivityEvent(
            id=str(uuid4()),
            scope=user.scope,
            event_type="WEALTH_COMPARISON",
            reference_id=ident,
            description=f"IRA cash-only comparison: {out}.",
        )
    )
    await append_audit_event(
        db,
        scope=user.scope,
        actor=user.id,
        event_type="WEALTH_COMPARISON",
        causal_refs=[ident, m.id],
    )
    return plan
