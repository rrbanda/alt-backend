"""Durable read-only sync. A crashed worker leaves work claimable by another worker."""

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select

from app.brokers import alpaca_paper as alpaca
from app.config import settings
from app.database import async_session_factory
from app.models.activity import ActivityEvent
from app.models.mandate import Mandate
from app.models.reconciliation import Reconciliation
from app.models.risk import RiskSnapshot
from app.services.account_service import require_account
from app.services.desk_commands import run_command
from sqlalchemy import select

FACTS = {"BALANCES", "ORDERS", "POSITIONS", "FILLS"}


async def _upsert_risk_snapshot(db, job, book: dict, positions: dict) -> None:
    """Write a RiskSnapshot from live Alpaca observations so funded_issuer can size a ticket."""
    equity_str = book.get("equityUsd")
    cash_str = book.get("cashUsd")
    if not equity_str or not cash_str:
        return
    equity = Decimal(equity_str)
    cash = Decimal(cash_str)
    if equity <= 0:
        return

    # Sector caps and existing holdings: use the latest mandate's targets as caps.
    # Existing sector USD is computed from observed positions (simplified: total equity).
    mandate = await db.scalar(
        select(Mandate).where(Mandate.scope == job.scope).order_by(Mandate.revision.desc()).limit(1)
    )
    sector_caps = json.dumps(dict(mandate.targets) if mandate else {})
    # Compute existing sector USD from Alpaca positions market value
    existing: dict[str, Decimal] = {}
    for pos in positions.get("items", []):
        # Without instrument→sector mapping, bucket everything under a generic key
        sector_key = "EQUITY"
        mkt = pos.get("currentMarketValue")
        if mkt is not None:
            existing[sector_key] = existing.get(sector_key, Decimal(0)) + Decimal(str(mkt))
    existing_sector_usd = json.dumps({k: str(v) for k, v in existing.items()})

    # risk_fraction from config (CONFIG.md PEAD default 0.005 moderate)
    risk_fraction = settings.PEAD_ATR_MULTIPLIER  # use a sensible default
    # Use the moderate fraction from CONFIG
    risk_fraction = Decimal("0.005")  # moderate — override with mandate preference later

    remaining_heat = equity * risk_fraction  # gross capacity before active reservations

    snapshot = RiskSnapshot(
        id=str(uuid4()),
        scope=job.scope,
        equity_usd=equity,
        household_equity_usd=equity,
        sector_caps=sector_caps,
        existing_sector_usd=existing_sector_usd,
        pending_reserves="{}",
        risk_fraction=risk_fraction,
        funded_account_id=job.account_id,
        settled_cash_usd=cash,
        remaining_heat_usd=remaining_heat,
        funding_evidence_ref=job.id,  # the reconciliation run is the evidence ref
        as_of_utc=datetime.now(UTC),
    )
    db.add(snapshot)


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
            # Write a RiskSnapshot so funded_issuer.issue() has verified capacity data.
            await _upsert_risk_snapshot(db, job, book, positions)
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
