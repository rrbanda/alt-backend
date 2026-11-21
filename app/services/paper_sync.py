"""Durable read-only sync. A crashed worker leaves work claimable by another worker."""

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select

from app.brokers import alpaca_paper as alpaca
from app.config import settings
from app.database import async_session_factory
from app.models.activity import ActivityEvent
from app.models.reconciliation import Reconciliation
from app.services.account_service import require_account
from app.services.desk_commands import run_command

FACTS = {"BALANCES", "ORDERS", "POSITIONS", "FILLS"}


def receipt(job):
    result = json.loads(job.result or "{}")
    return dict(
        runId=job.id,
        accountId=job.account_id,
        status=result.get("state", "PENDING"),
        coverage=result.get("coverage", "UNAVAILABLE"),
        coveredFacts=result.get("covered", []),
        unresolvedRefs=result.get("unresolved", []),
        through=job.completed_at,
    )


async def queue(db, user, account_id, key, operation, terms):
    account = await require_account(db, account_id, user.scope)
    alpaca.configured()
    alpaca.assert_binding(account)
    facts = terms.get("facts", sorted(FACTS))
    if not facts or set(facts) - FACTS:
        alpaca.fail("UNSUPPORTED_RECONCILIATION_FACT", 422)

    async def create():
        job = Reconciliation(
            id=str(uuid4()),
            scope=user.scope,
            account_id=account_id,
            status="PENDING",
            result=json.dumps({"adapter": "ALPACA_PAPER", "requested": facts}),
        )
        db.add(job)
        await db.flush()
        if operation == "requestReconciliation":
            return receipt(job)
        return dict(
            operationId=job.id,
            resourceId=account_id,
            revision=1,
            state="PENDING",
            receiptUrl=f"/api/v1/reconciliations/{job.id}",
        )

    accepted = await run_command(db, user, operation, account_id, key, terms, create)
    await db.commit()  # Worker has an independent session.
    return accepted


async def process(run_id, scope, *, sessions=async_session_factory):
    async with sessions.begin() as db:
        job = await db.scalar(
            select(Reconciliation)
            .where(
                Reconciliation.id == run_id,
                Reconciliation.scope == scope,
                Reconciliation.status == "PENDING",
            )
            .with_for_update(skip_locked=True)
        )
        if not job:
            return
        result = json.loads(job.result or "{}")
        if result.get("adapter") != "ALPACA_PAPER":
            return
        try:
            a = await require_account(db, job.account_id, job.scope)
            book = await alpaca.observations(a)
            positions = await alpaca.positions(a)
            observed = {"book": book, "positions": positions}
            # Orders and fills are bounded samples; no proof of whole-account history or protection.
            result.update(
                state="UNRESOLVED",
                coverage="PARTIAL",
                covered=result["requested"],
                unresolved=["HISTORY_AND_PROTECTION_NOT_RECONCILED"],
                observations=observed,
            )
            job.status = "COMPLETED"
        except HTTPException as exc:
            result.update(state="FAILED", coverage="UNAVAILABLE", unresolved=[exc.detail["error"]])
            job.status = "FAILED"
        job.result = json.dumps(result, default=lambda x: x.isoformat())
        job.completed_at = datetime.now(UTC)
        db.add(
            ActivityEvent(
                id=str(uuid4()),
                scope=scope,
                account_id=job.account_id,
                event_type="PAPER_SYNC",
                reference_id=run_id,
                description=f"Alpaca paper sync: {result['state']}.",
            )
        )


async def recover():
    alpaca.configured()
    async with async_session_factory() as db:
        ids = (
            await db.scalars(
                select(Reconciliation.id)
                .where(
                    Reconciliation.scope == settings.gate_scope, Reconciliation.status == "PENDING"
                )
                .order_by(Reconciliation.started_at)
            )
        ).all()
    for run_id in ids:
        await process(run_id, settings.gate_scope)


if __name__ == "__main__":
    asyncio.run(recover())
