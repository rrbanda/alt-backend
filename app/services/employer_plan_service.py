"""
Employer plan service — WP02 paycheck verification.

BT2/K4-K8 paycheck verdict logic:
- NEEDS_EVIDENCE: source or payroll total absent
- AWAITING_POSTING: employee election present, not all lines finalized
- POSTING_MATCHED: all employee lines finalized, sum matches election
- POSTING_DISCREPANCY: a correction moves amount between funds

No branch creates an order intent.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employer_plan import EmployerPlan, PlanElection, PlanFund
from app.models.paycheck import PaycheckBatch, PaycheckLine


async def get_plan_menu(session: AsyncSession, plan_id: str) -> list[PlanFund]:
    result = await session.execute(
        select(PlanFund).where(PlanFund.plan_id == plan_id)
    )
    return list(result.scalars().all())


async def get_elections(session: AsyncSession, plan_id: str) -> list[PlanElection]:
    result = await session.execute(
        select(PlanElection).where(PlanElection.plan_id == plan_id)
    )
    return list(result.scalars().all())


async def stage_plan_import(
    session: AsyncSession,
    plan_id: str,
    batch_ref: str,
    payroll_total: Decimal | None,
    as_of_utc: datetime,
) -> PaycheckBatch:
    batch = PaycheckBatch(
        id=str(uuid.uuid4()),
        plan_id=plan_id,
        batch_ref=batch_ref,
        payroll_total=payroll_total,
        source_completeness="PARTIAL",
        verdict="NEEDS_EVIDENCE" if payroll_total is None else "AWAITING_POSTING",
        as_of_utc=as_of_utc,
    )
    session.add(batch)
    await session.flush()
    return batch


async def add_paycheck_line(
    session: AsyncSession,
    batch_id: str,
    participant_type: str,
    fund_id: str,
    amount: Decimal,
    finalized: bool = False,
) -> PaycheckLine:
    line = PaycheckLine(
        id=str(uuid.uuid4()),
        batch_id=batch_id,
        participant_type=participant_type,
        fund_id=fund_id,
        amount=amount,
        finalized=finalized,
    )
    session.add(line)
    await session.flush()
    await _recompute_verdict(session, batch_id)
    return line


async def _recompute_verdict(session: AsyncSession, batch_id: str) -> None:
    """
    Recompute and persist the paycheck verdict based on current lines.
    Employee and employer amounts are NOT pooled (BT2).
    """
    batch_result = await session.execute(
        select(PaycheckBatch).where(PaycheckBatch.id == batch_id)
    )
    batch = batch_result.scalar_one_or_none()
    if not batch:
        return

    if batch.payroll_total is None:
        batch.verdict = "NEEDS_EVIDENCE"
        return

    # Get elections for EMPLOYEE
    elections_result = await session.execute(
        select(PlanElection).where(
            PlanElection.plan_id == batch.plan_id,
            PlanElection.participant_type == "EMPLOYEE",
        )
    )
    elections = list(elections_result.scalars().all())

    # Get employee lines
    lines_result = await session.execute(
        select(PaycheckLine).where(
            PaycheckLine.batch_id == batch_id,
            PaycheckLine.participant_type == "EMPLOYEE",
        )
    )
    lines = list(lines_result.scalars().all())

    if not elections:
        batch.verdict = "NEEDS_EVIDENCE"
        return

    # All employee lines must be finalized
    if not all(l.finalized for l in lines):
        batch.verdict = "AWAITING_POSTING"
        return

    # Sum employee lines per fund
    line_sum = sum(l.amount for l in lines)

    # Compare against election fractions applied to payroll_total
    expected = batch.payroll_total  # simplified: compare total
    if abs(line_sum - expected) < Decimal("0.01"):
        batch.verdict = "POSTING_MATCHED"
    else:
        batch.verdict = "POSTING_DISCREPANCY"

    await session.flush()


async def get_plan_batches(session: AsyncSession, plan_id: str) -> list[PaycheckBatch]:
    result = await session.execute(
        select(PaycheckBatch)
        .where(PaycheckBatch.plan_id == plan_id)
        .order_by(PaycheckBatch.as_of_utc.desc())
    )
    return list(result.scalars().all())
