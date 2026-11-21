from hashlib import sha256
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from app.models.alert import Alert
from app.models.gate import TradingGate
from app.models.order import OrderProjection


async def incident(db, e, reason):
    """Persist freeze and critical alert together. Recovery never automatically reopens."""
    env, install = e.scope.split(":", 1)
    await db.execute(
        insert(TradingGate)
        .values(
            environment=env,
            installation_id=install,
            gate_status="FROZEN",
            updated_by="postfill-monitor",
        )
        .on_conflict_do_update(
            index_elements=["environment", "installation_id"],
            set_={"gate_status": "FROZEN", "updated_by": "postfill-monitor"},
        )
    )
    ident = sha256((e.scope + ":" + e.leg_id + ":" + reason).encode()).hexdigest()
    await db.execute(
        insert(Alert)
        .values(
            id=ident,
            scope=e.scope,
            account_id=e.terms["deskAccount"],
            severity="CRITICAL",
            alert_type=reason,
            message="Managed protection requires reconciliation: " + reason,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    p = await db.scalar(
        select(OrderProjection).where(OrderProjection.leg_id == e.leg_id).with_for_update()
    )
    if p and reason not in {
        "STOP_PROTECTION_GAP",
        "SESSION_20_REVIEW_REQUIRED",
        "SESSION_20_OVERDUE",
    }:
        p.protection_status = "UNCONFIRMED"
        p.reconciliation_status = reason
