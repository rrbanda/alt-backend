"""AR-005 / BT2: adjudicate a provider batch, never an exchange or an order."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import UTC
from decimal import Decimal, localcontext
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account, SourceDocument
from app.models.book_snapshot import BookSnapshot, ImportTerms
from app.models.employer_plan import (
    EmployerPlan,
    PlanBalanceValue,
    PlanComparison,
    PlanElection,
    PlanFund,
)
from app.models.paycheck import PaycheckBatch, PaycheckLine
from app.schemas.employer_plan import (
    ComparisonRequest,
    PayrollObservation,
    PlanComparisonOut,
    Posting,
)

PROVIDER_RECORDS = {"PROVIDER_DOCUMENT", "PROVIDER_FEED"}


class NotFound(Exception):
    pass


class EvidenceConflict(Exception):
    pass


async def require_plan(
    session: AsyncSession, scope: str, plan_id: str, *, lock: bool = False
) -> EmployerPlan:
    query = (
        select(EmployerPlan)
        .join(Account)
        .where(
            EmployerPlan.id == plan_id,
            EmployerPlan.scope == scope,
            Account.scope == scope,
            Account.type == "PLAN_401K",
        )
    )
    if lock:
        query = query.with_for_update(of=EmployerPlan)
    plan = await session.scalar(query)
    if not plan:
        raise NotFound
    return plan


async def get_plan_menu(session: AsyncSession, scope: str, plan_id: str) -> list[PlanFund]:
    await require_plan(session, scope, plan_id)
    return list(
        await session.scalars(
            select(PlanFund).where(PlanFund.plan_id == plan_id).order_by(PlanFund.fund_id)
        )
    )


async def get_elections(session: AsyncSession, scope: str, plan_id: str) -> list[PlanElection]:
    await require_plan(session, scope, plan_id)
    return list(
        await session.scalars(
            select(PlanElection)
            .where(PlanElection.plan_id == plan_id)
            .order_by(PlanElection.effective_date, PlanElection.id)
        )
    )


def _canonical_lines(lines: tuple[Posting, ...]) -> list[Posting]:
    identified: dict[str, Posting] = {}
    unidentified: list[Posting] = []
    for line in lines:
        if line.activity_ref is None:
            unidentified.append(line)
        elif identified.setdefault(line.activity_ref, line) != line:
            raise EvidenceConflict("Conflicting rows for one provider activity.")
    return sorted([*identified.values(), *unidentified], key=lambda p: p.model_dump_json())


def _record_amounts(amounts: dict[str, Decimal]) -> dict[str, str]:
    return {fund: format(amount, "f") for fund, amount in sorted(amounts.items())}


def _adjudicate(  # noqa: C901 — refactor debt (split this function)
    batch: PaycheckBatch,
    lines: list[Posting],
    elections: list[PlanElection],
    increments: dict[str, Decimal],
) -> tuple[str, str]:
    if (
        batch.evidence_kind not in PROVIDER_RECORDS
        or not batch.evidence_ref
        or not batch.source_code
        or not batch.payroll_date
        or batch.payroll_total is None
        or batch.payroll_total <= 0
        or batch.payroll_date > batch.as_of_utc.date()
    ):
        return "NEEDS_EVIDENCE", "PAYROLL_ATTRIBUTION_REQUIRED"
    # Undated accepted records may compete with the apparently applicable one.
    candidates = [
        e
        for e in elections
        if e.participant_type == "EMPLOYEE"
        and e.source_code in (None, batch.source_code)
        and e.provider_accepted
    ]
    if any(not e.effective_date or not e.source_code for e in candidates):
        return "NEEDS_EVIDENCE", "ELECTION_APPLICABILITY_UNKNOWN"
    dated = [e for e in candidates if e.effective_date and e.effective_date <= batch.payroll_date]
    if not dated:
        return "NEEDS_EVIDENCE", "APPLICABLE_ELECTION_REQUIRED"
    latest = max(e.effective_date for e in dated if e.effective_date)
    chosen = [e for e in dated if e.effective_date == latest]
    refs = {e.evidence_ref for e in chosen}
    if (
        len(refs) != 1
        or not chosen[0].evidence_ref
        or any(
            e.evidence_kind not in PROVIDER_RECORDS
            or e.fund_id not in increments
            or not 0 <= e.fraction <= 1
            for e in chosen
        )
        or len({e.fund_id for e in chosen}) != len(chosen)
        or sum(e.fraction for e in chosen) != 1
    ):
        return "NEEDS_EVIDENCE", "AMBIGUOUS_OR_INCOMPLETE_ELECTION"
    batch.election_ref = chosen[0].evidence_ref
    expected = {e.fund_id: batch.payroll_total * e.fraction for e in chosen}
    if any(
        increments[fund] <= 0 or amount % increments[fund] != 0 for fund, amount in expected.items()
    ):
        return "NEEDS_EVIDENCE", "PLAN_ROUNDING_RULE_REQUIRED"
    batch.expected_usd = _record_amounts(expected)

    eligible: list[Posting] = []
    for line in lines:
        if line.participant_type != "EMPLOYEE" or line.activity_kind in (
            "TRANSFER",
            "EXCHANGE",
            "REINVESTMENT",
        ):
            continue
        if not line.source_code:
            return "NEEDS_EVIDENCE", "POSTING_SOURCE_UNKNOWN"
        if line.source_code != batch.source_code:
            continue
        if not line.activity_ref or line.activity_kind is None or line.fund_id not in increments:
            return "NEEDS_EVIDENCE", "UNRESOLVED_POSTING"
        eligible.append(line)
    if batch.source_completeness == "UNKNOWN":
        return "NEEDS_EVIDENCE", "BATCH_COVERAGE_UNKNOWN"
    if (
        batch.source_completeness != "COMPLETE"
        or not eligible
        or any(not line.finalized for line in eligible)
    ):
        return "AWAITING_POSTING", "ELIGIBLE_BATCH_INCOMPLETE"

    actual: dict[str, Decimal] = defaultdict(Decimal)
    for line in eligible:
        actual[line.fund_id] += line.amount
    funds = expected.keys() | actual.keys()
    batch.observed_usd = _record_amounts({fund: actual.get(fund, Decimal(0)) for fund in funds})
    batch.expected_usd = _record_amounts({fund: expected.get(fund, Decimal(0)) for fund in funds})
    if sum(actual.values()) != batch.payroll_total:
        return "NEEDS_EVIDENCE", "CONTROL_TOTAL_NOT_RECONCILED"
    if any(actual.get(fund, 0) != expected.get(fund, 0) for fund in funds):
        return "POSTING_DISCREPANCY", "FUND_ALLOCATION_DIFFERS"
    return "POSTING_MATCHED", "SOURCE_ALLOCATION_MATCHED"


async def record_payroll(
    session: AsyncSession, scope: str, plan_id: str, observation: PayrollObservation
) -> PaycheckBatch:
    """Trusted normalized evidence only. Persist a whole receipt revision atomically."""
    await require_plan(session, scope, plan_id, lock=True)
    lines = _canonical_lines(observation.lines)
    payload = observation.model_dump(mode="json", exclude={"lines"})
    payload["lines"] = [p.model_dump(mode="json") for p in lines]
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    history = select(PaycheckBatch).where(
        PaycheckBatch.plan_id == plan_id,
        PaycheckBatch.batch_ref == observation.batch_ref,
        PaycheckBatch.source_code.is_not_distinct_from(observation.source_code),
        PaycheckBatch.revision.is_not(None),
    )
    prior = await session.scalar(history.where(PaycheckBatch.revision == observation.revision))
    if prior:
        if digest != prior.input_digest:
            raise EvidenceConflict("Provider revision already exists with different evidence.")
        return prior
    latest = await session.scalar(history.order_by(PaycheckBatch.revision.desc()).limit(1))
    if latest and (
        not latest.revision
        or latest.revision >= observation.revision
        or (latest.payroll_date and observation.payroll_date != latest.payroll_date)
    ):
        raise EvidenceConflict("Stale revision or conflicting payroll identity.")
    batch = PaycheckBatch(
        **observation.model_dump(exclude={"lines", "as_of_utc"}),
        as_of_utc=observation.as_of_utc.astimezone(UTC),
        id=str(uuid4()),
        plan_id=plan_id,
        input_digest=digest,
        prior_receipt_id=latest.id if latest else None,
    )
    elections = await get_elections(session, scope, plan_id)
    menu = await get_plan_menu(session, scope, plan_id)
    with localcontext() as ctx:
        ctx.prec = 90  # exact products of two NUMERIC(38,18) inputs
        batch.verdict, batch.reason_code = _adjudicate(
            batch, lines, elections, {f.fund_id: f.min_increment for f in menu}
        )
    session.add(batch)
    await session.flush()
    session.add_all(
        [PaycheckLine(id=str(uuid4()), batch_id=batch.id, **p.model_dump()) for p in lines]
    )
    await session.flush()
    return batch


async def compare_plan_paths(
    session: AsyncSession,
    scope: str,
    actor: str,
    plan_id: str,
    intent_key: str,
    request: ComparisonRequest,
) -> PlanComparisonOut:
    """Compare evidenced USD balances with the target, independently of payroll eligibility."""
    plan = await require_plan(session, scope, plan_id, lock=True)
    digest = hashlib.sha256(json.dumps(request.model_dump(), sort_keys=True).encode()).hexdigest()
    previous = await session.scalar(
        select(PlanComparison).where(
            PlanComparison.plan_id == plan_id,
            PlanComparison.actor == actor,
            PlanComparison.intent_key == intent_key,
        )
    )
    if previous:
        if previous.input_digest != digest:
            raise EvidenceConflict("Command key reused with different comparison inputs.")
        return PlanComparisonOut.model_validate(previous.result)
    snapshot = await session.scalar(
        select(BookSnapshot)
        .where(
            BookSnapshot.id == request.snapshotId,
            BookSnapshot.account_id == plan.account_id,
            BookSnapshot.scope == scope,
        )
        .with_for_update()
    )
    if snapshot is None:
        raise NotFound
    total = snapshot.control_total
    if (
        not snapshot.matched
        or snapshot.snapshot_type != "FULL"
        or snapshot.superseded_by
        or not isinstance(total, Decimal)
        or total <= 0
    ):
        raise EvidenceConflict("A current reconciled full snapshot with a USD total is required.")
    values = list(
        await session.scalars(
            select(PlanBalanceValue).where(
                PlanBalanceValue.plan_id == plan_id,
                PlanBalanceValue.snapshot_id == snapshot.id,
                PlanBalanceValue.menu_ref == request.menuEvidenceRef,
            )
        )
    )
    current: dict[str, Decimal] = defaultdict(Decimal)
    with localcontext() as ctx:
        ctx.prec = 90
        terms = await session.get(ImportTerms, snapshot.id)
        if terms and not values:
            # Participant menu is context for a scenario, never an exchange permission.
            menu = await session.scalar(
                select(SourceDocument.id).where(
                    SourceDocument.id == request.menuEvidenceRef,
                    SourceDocument.kind == "MENU",
                    SourceDocument.account_id == plan.account_id,
                )
            )
            if not menu:
                raise EvidenceConflict("An account-scoped plan menu document is required.")
            for holding in terms.rows:
                asset = holding["classification"]
                if asset.strip().upper() in {"", "UNKNOWN"}:
                    raise EvidenceConflict("Unresolved classification.")
                current[asset] += Decimal(holding["market_value"])
        for row in values:
            if row.asset_class.strip().upper() in {"", "UNKNOWN"} or row.market_value_usd < 0:
                raise EvidenceConflict("Unresolved valuation or asset class.")
            current[row.asset_class] += row.market_value_usd
        if sum(current.values()) != total:
            raise EvidenceConflict("Classified USD market values must reconcile to the snapshot.")
        target = {
            key: Decimal(request.targetWeights.get(key, "0")) * total
            for key in current.keys() | request.targetWeights.keys()
        }
        delta = {key: value - current[key] for key, value in target.items()}
        options = []
        if terms:
            cumulative, last, projected = Decimal(0), Decimal(0), {}
            for asset in sorted(current):
                cumulative += current[asset]
                next_weight = (cumulative / total).quantize(Decimal("1e-18"))
                projected[asset] = format(next_weight - last, "f")
                last = next_weight
            options.append(
                dict(
                    option="KEEP",
                    feasible=True,
                    reasonCodes=["NO_CHANGE"],
                    exchangeUsd="0",
                    projectedWeights=projected,
                    followUp="Keep existing holdings and elections.",
                )
            )
    result = PlanComparisonOut(
        comparisonId=str(uuid4()),
        revision=1,
        snapshotId=snapshot.id,
        observedAt=snapshot.as_of_utc,
        assumptions=request.assumptions,
        currentUsd=_record_amounts(current),
        targetUsd=_record_amounts(target),
        differenceUsd=_record_amounts(delta),
        options=options,
        missingEvidence=["VERIFIED_EXCHANGE_RULES", "QUALIFIED_FUTURE_SOURCE_AND_SCHEDULE"],
    )
    session.add(
        PlanComparison(
            id=result.comparisonId,
            plan_id=plan_id,
            actor=actor,
            intent_key=intent_key,
            input_digest=digest,
            result=result.model_dump(mode="json"),
        )
    )
    await session.flush()
    return result
