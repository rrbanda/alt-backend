"""AR-005 / K1: participant JSON statement reader. No provider qualification implied."""

import json
from datetime import UTC, date, datetime, time
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from app.models.account import SourceDocument
from app.models.book_snapshot import BookSnapshot, ImportTerms
from app.models.holding import Holding
from app.services import book_service

Amount = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,19})(\.[0-9]{1,18})?$")]


class Row(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fundId: str = Field(min_length=1, max_length=128)
    units: Amount | None
    valueUsd: Amount | None
    assetClass: str = Field(min_length=1, max_length=32)
    change: Literal["UPSERT", "REMOVE"]


class PlanImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    baseSnapshotId: str | None
    sourceRef: str
    sourceDigest: str = Field(pattern=r"^[0-9a-f]{64}$")
    observedDate: date
    timezone: str
    currency: Literal["USD"]
    kind: Literal["FULL", "DELTA"]
    cashTreatment: str
    controlTotalUsd: Amount | None = None
    rows: list[Row]


class Confirm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expectedRevision: int = Field(ge=1)


async def preview(db, user, plan, body):
    return await preview_account(db, user, plan.account_id, body)


async def preview_account(db, user, account_id, body):
    doc = await db.scalar(
        select(SourceDocument).where(
            SourceDocument.id == body.sourceRef, SourceDocument.account_id == account_id
        )
    )
    if doc is None:
        raise HTTPException(404, {"error": "SOURCE_NOT_FOUND"})
    if (
        doc.digest != body.sourceDigest
        or doc.kind != "STATEMENT"
        or doc.source_date != body.observedDate
    ):
        raise HTTPException(409, {"error": "SOURCE_MISMATCH"})
    if body.kind != "FULL" or doc.media_type != "application/json":
        raise HTTPException(422, {"error": "FULL_JSON_STATEMENT_REQUIRED"})
    try:
        source = json.loads(doc.content)
        if (
            not isinstance(source, dict)
            or any(
                source[k] != getattr(body, k)
                for k in ("currency", "kind", "cashTreatment", "timezone", "controlTotalUsd")
            )
            or (
                source["observedDate"] != body.observedDate.isoformat()
                or body.controlTotalUsd is None
                or body.cashTreatment != "INCLUDED_IN_ROWS"
            )
        ):
            raise ValueError()
        expected = [r.model_dump() for r in body.rows]
        if source["rows"] != expected or any(r.change != "UPSERT" for r in body.rows):
            raise ValueError()
        rows = [
            dict(
                instrument_id=r.fundId,
                quantity=r.units,
                market_value=r.valueUsd,
                classification=r.assetClass,
                cost_basis=source["costBasisPerUnitUsd"][r.fundId],
            )
            for r in body.rows
        ]
        observed = datetime.combine(doc.source_date, time.min, ZoneInfo(body.timezone))
        if observed > datetime.now(UTC):
            raise ValueError()
        snapshot = await book_service.stage_import(
            db,
            user.scope,
            account_id,
            "PARTICIPANT_JSON",
            doc.digest,
            body.kind,
            observed,
            book_service._number(body.controlTotalUsd),
            rows,
        )
    except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError, ValidationError):
        raise HTTPException(422, {"error": "STATEMENT_TERMS_OR_CONTROL_TOTAL_INVALID"}) from None
    prior = await db.scalar(
        select(BookSnapshot).where(
            BookSnapshot.scope == user.scope,
            BookSnapshot.account_id == account_id,
            BookSnapshot.matched.is_(True),
            BookSnapshot.superseded_by.is_(None),
        )
    )
    if (prior.id if prior else None) != body.baseSnapshotId:
        raise HTTPException(409, {"error": "BASE_SNAPSHOT_CHANGED"})
    prior_rows = (
        (
            await db.scalars(
                select(Holding.instrument_id).where(
                    Holding.scope == user.scope,
                    Holding.account_id == account_id,
                    Holding.source_id == prior.id,
                )
            )
        ).all()
        if prior
        else []
    )
    ids = {r.fundId for r in body.rows}
    terms = await db.get(ImportTerms, snapshot.id)
    if terms and (terms.source_ref != doc.id or terms.base != body.baseSnapshotId):
        raise HTTPException(409, {"error": "ALREADY_STAGED_WITH_DIFFERENT_SOURCE"})
    if not terms:
        db.add(
            ImportTerms(
                id=snapshot.id,
                rows=rows,
                base=body.baseSnapshotId,
                source_ref=doc.id,
                observed=doc.source_date,
            )
        )
    return dict(
        importId=snapshot.id,
        revision=1,
        baseSnapshotId=body.baseSnapshotId,
        state="READY",
        additions=sorted(ids - set(prior_rows)),
        changes=sorted(ids & set(prior_rows)),
        removals=sorted(set(prior_rows) - ids),
        reasonCodes=["PARTICIPANT_STATEMENT"],
    )


async def confirm(db, user, import_id, revision):
    found = (
        await db.execute(
            select(BookSnapshot, ImportTerms)
            .join(ImportTerms, ImportTerms.id == BookSnapshot.id)
            .where(BookSnapshot.scope == user.scope, BookSnapshot.id == import_id)
        )
    ).one_or_none()
    if not found:
        raise HTTPException(404, {"error": "IMPORT_NOT_FOUND"})
    snap, terms = found
    if revision != 1:
        raise HTTPException(409, {"error": "REVISION_CONFLICT"})
    try:
        await book_service.confirm_import(
            db,
            snap.id,
            terms.rows,
            scope=user.scope,
            account_id=snap.account_id,
            expected_prior_id=terms.base,
        )
    except ValueError:
        raise HTTPException(409, {"error": "SNAPSHOT_CONFLICT"}) from None
    return dict(
        snapshotId=snap.id,
        revision=1,
        accountId=snap.account_id,
        observedDate=terms.observed.isoformat(),
        totalUsd=format(snap.control_total, "f"),
        coverage="COMPLETE",
        evidenceRefs=[terms.source_ref],
    )
