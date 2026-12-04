"""Net realized P&L requires a complete independently reconciled USD cost statement."""

from dataclasses import dataclass
from decimal import Decimal

from app.research.decisions import digest


@dataclass(frozen=True)
class FinalFees:
    source_ref: str
    total_usd: Decimal


# Read-only reviewed statements: (scope, desk, native, position, full execution digest).
# No ingestion endpoint. An absent fee activity or a budgeted fee is not a statement.
FINAL_FEES: dict[tuple[str, str, str, str, str], FinalFees] = {}


async def overrun(db, scope, desk, position, reserve, actual, source):
    """New standing entries check unacknowledged critical alerts. Never cancel exits."""
    if actual is None or not source or Decimal(actual) <= Decimal(reserve):
        return
    from sqlalchemy.dialects.postgresql import insert

    from app.models.alert import Alert

    key = digest(["PAPER_FEE_RESERVE_EXCEEDED", scope, desk, position, str(actual), source])
    await db.execute(
        insert(Alert)
        .values(
            id=key,
            scope=scope,
            account_id=desk,
            severity="CRITICAL",
            alert_type="PAPER_FEE_RESERVE_EXCEEDED",
            message=f"Attributed fee ${actual} exceeds estimated reserve ${reserve}. Reconcile before new entries.",  # noqa: E501
        )
        .on_conflict_do_nothing()
    )


def settlement(plan, executions, gross):
    key = (plan["scope"], plan["desk"], plan["account"], plan["id"], digest(executions))
    evidence = FINAL_FEES.get(key)
    from app.config import settings

    if settings.PAPER_COST_STATEMENT_DIR and settings.ENVIRONMENT == "paper":
        from app.services.swing_cost_statement import lookup

        item = lookup(
            settings.PAPER_COST_STATEMENT_DIR,
            settings.PAPER_COST_STATEMENT_PUBLIC_KEY,
            plan,
            executions,
        )
        evidence = FinalFees(*item) if item else None
    if (
        not executions
        or not evidence
        or not evidence.source_ref
        or not evidence.total_usd.is_finite()
        or evidence.total_usd < 0
    ):
        return dict(realizedNetUsd=None, feesUsd=None, feeEvidenceRef=None)
    return dict(
        realizedNetUsd=str(Decimal(gross) - evidence.total_usd),
        feesUsd=str(evidence.total_usd),
        feeEvidenceRef=evidence.source_ref,
    )


async def reconcile_closed(db, position):
    """Late statement: append a separate accounting receipt, never reopen the position."""
    from sqlalchemy.dialects.postgresql import insert

    from app.models.momentum_worker import MomentumObservation

    obs = position.observation
    if position.state != "CLOSED" or not obs or obs.get("realizedGrossUsd") is None:
        return
    fees = settlement(position.terms["plan"], obs["executions"], obs["realizedGrossUsd"])
    if fees["realizedNetUsd"] is None or fees.items() <= obs.items():
        return
    position.observation = obs | fees
    if position.terms["plan"].get("standingGrant"):
        await overrun(
            db,
            position.scope,
            position.account_id,
            position.id,
            position.terms["plan"]["feeBoundUsd"],
            fees["feesUsd"],
            fees["feeEvidenceRef"],
        )
    receipt = position.observation | dict(state="CLOSED", event="FINAL_FEES")
    await db.execute(
        insert(MomentumObservation)
        .values(id=digest([position.id, receipt]), position_id=position.id, receipt=receipt)
        .on_conflict_do_nothing()
    )
