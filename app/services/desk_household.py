import json
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select

from app.config import settings
from app.models.account import Account
from app.models.book_snapshot import BookSnapshot, ImportTerms
from app.models.mandate import Mandate
from app.services.audit import append_audit_event
from app.services.statement_intake import Amount


class Terms(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expectedRevision: int = Field(ge=0)
    accountIds: list[str] = Field(min_length=1)
    goal: str
    targetWeights: dict[str, Annotated[str, Field(pattern=r"^(0(\.[0-9]{1,18})?|1(\.0{1,18})?)$")]]
    cashReserveUsd: Amount
    taxableSalesPreference: Literal["AVOID", "MINIMIZE", "ALLOW"]

    @field_validator("targetWeights")
    @classmethod
    def normalized(cls, value):
        from fractions import Fraction

        if any(not k.strip() for k in value) or sum(Fraction(x) for x in value.values()) != 1:
            raise ValueError("Weights must total one.")
        return value


def view(m):
    if m.desk_terms is None:
        raise HTTPException(503, {"error": "LEGACY_MANDATE_REQUIRES_REVIEW"})
    return m.desk_terms | dict(
        mandateId=m.id, revision=m.revision, effectiveAt=m.confirmed_at.isoformat()
    )


async def save(db, user, terms):
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended("mandate:" + user.scope, 0)))
    )
    current = await db.scalar(select(func.max(Mandate.revision)).where(Mandate.scope == user.scope))
    if (current or 0) != terms.expectedRevision:
        raise HTTPException(409, {"error": "REVISION_CONFLICT"})
    ids = (
        await db.scalars(
            select(Account.id).where(
                Account.scope == user.scope,
                Account.id.in_(terms.accountIds),
                Account.disconnected_at.is_(None),
            )
        )
    ).all()
    if len(ids) != len(terms.accountIds):
        raise HTTPException(422, {"error": "INVALID_MANDATE_ACCOUNTS"})
    m = Mandate(
        id=str(uuid4()),
        scope=user.scope,
        revision=(current or 0) + 1,
        confirmed_at=datetime.now(UTC),
        confirmed_by=user.id,
        targets=json.dumps(terms.targetWeights),
        drift_threshold_pct=settings.AUTOPILOT_DRIFT_THRESHOLD_PCT,
        desk_terms=terms.model_dump(exclude={"expectedRevision"}),
    )
    db.add(m)
    await append_audit_event(
        db, scope=user.scope, actor=user.id, event_type="MANDATE_SAVED", causal_refs=[m.id]
    )
    return view(m)


async def household(db, scope):
    # Use only confirmed statement valuations. Unknown accounts never become zero balances.
    q = (
        select(Account.id, BookSnapshot, ImportTerms)
        .select_from(Account)
        .outerjoin(
            BookSnapshot,
            (BookSnapshot.account_id == Account.id)
            & (BookSnapshot.scope == scope)
            & BookSnapshot.matched.is_(True)
            & BookSnapshot.superseded_by.is_(None),
        )
        .outerjoin(ImportTerms, ImportTerms.id == BookSnapshot.id)
        .where(Account.scope == scope)
        .order_by(Account.id)
    )
    rows = (await db.execute(q)).all()
    snapshots, missing, assets = [], [], {}
    with localcontext() as ctx:
        ctx.prec = 90
        for account, snap, terms in rows:
            if not terms or not snap:
                missing.append(account)
                continue
            snapshots.append(
                dict(
                    snapshotId=snap.id,
                    revision=1,
                    accountId=account,
                    observedDate=terms.observed.isoformat(),
                    totalUsd=format(snap.control_total, "f"),
                    coverage="COMPLETE",
                    evidenceRefs=[terms.source_ref],
                )
            )
            for row in terms.rows:
                key = row["classification"]
                assets[key] = assets.get(key, Decimal(0)) + Decimal(row["market_value"])
        total = sum(assets.values())
        if not total:
            raise HTTPException(503, {"error": "HOUSEHOLD_WEIGHTS_UNAVAILABLE"})
        # Quantize cumulative fractions so the published decimal weights sum exactly to one.
        weights, amount, previous = {}, Decimal(0), Decimal(0)
        for key in sorted(assets):
            amount += assets[key]
            cumulative = (amount / total).quantize(Decimal("1e-18"))
            weights[key] = format(cumulative - previous, "f")
            previous = cumulative
    return dict(
        snapshotId=sha256(json.dumps([snapshots, missing], sort_keys=True).encode()).hexdigest(),
        asOf=min(s.as_of_utc for _, s, t in rows if t),
        coverage="PARTIAL" if missing else "COMPLETE",
        accountSnapshots=snapshots,
        totalUsd=None if missing else format(total, "f"),
        weights=weights,
        missingEvidence=missing,
    )
