"""
Household rebalancing planner — WP03.

H1 oracle (frozen clock, no fees, no deposits):
  IRA exchanges 6,838.30 → equity fund E, 82,171.25 → bond fund B
  Remaining IRA cash 5,990.45
  After-state: equity 321,866.30, bonds 114,952.25, cash 22,990.45
  Taxable sales: zero. No 401(k) instruction. No gateway intent.

Q3: no preset weights, no uninvested-cash alerts, UNKNOWN ≠ cash.
T3: drift breach is strict (> threshold), not ≥.
Infeasible when fund menu missing E or B — do not relax no-sale constraint.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.mandate import Mandate
from app.models.rebalance import PlanReceipt, RebalanceLeg, RebalancePlan


async def get_latest_mandate(session: AsyncSession, scope: str) -> Mandate | None:
    result = await session.execute(
        select(Mandate)
        .where(Mandate.scope == scope)
        .order_by(Mandate.revision.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def save_mandate(
    session: AsyncSession,
    scope: str,
    targets: dict[str, Decimal],
    drift_threshold_pct: Decimal,
    confirmed_by: str,
) -> Mandate:
    result = await session.execute(
        select(Mandate).where(Mandate.scope == scope).order_by(Mandate.revision.desc()).limit(1)
    )
    latest = result.scalar_one_or_none()
    next_rev = (latest.revision + 1) if latest else 1

    mandate = Mandate(
        id=str(uuid.uuid4()),
        scope=scope,
        revision=next_rev,
        targets=json.dumps({k: str(v) for k, v in targets.items()}),
        drift_threshold_pct=drift_threshold_pct,
        confirmed_at=datetime.now(timezone.utc),
        confirmed_by=confirmed_by,
    )
    session.add(mandate)
    await session.flush()
    return mandate


async def propose_rebalance(
    session: AsyncSession,
    scope: str,
    snapshot_id: str,
    mandate: Mandate,
    account_id: str,
    account_type: str,
    holdings: dict[str, Decimal],  # asset_class → USD value
    fund_menu: dict[str, str],     # asset_class → fund_id
    available_cash: Decimal,
    config_hash: str,
) -> RebalancePlan:
    """
    Deterministic planner. Same inputs → same legs every time.
    401(k) accounts: no instructions, no gateway intent.
    Infeasible when required fund missing from menu.
    UNKNOWN holdings excluded from allocation (Q3, H3).
    """
    targets: dict[str, Decimal] = {
        k: Decimal(v) for k, v in json.loads(mandate.targets).items()
    }
    total_equity = sum(v for k, v in holdings.items() if k != "UNKNOWN") + available_cash
    if total_equity <= 0:
        return await _infeasible(session, scope, snapshot_id, mandate.revision, config_hash,
                                 "No classifiable assets — cannot plan")

    legs: list[dict] = []
    feasible = True
    infeasibility_reason: str | None = None

    for asset_class, target_frac in targets.items():
        target_usd = total_equity * target_frac
        current_usd = holdings.get(asset_class, Decimal("0"))
        delta = target_usd - current_usd

        if abs(delta) == 0:
            continue

        fund_id = fund_menu.get(asset_class)
        if fund_id is None and account_type != "PLAN_401K":
            feasible = False
            infeasibility_reason = f"Fund for {asset_class} not in menu — infeasible"
            break

        if account_type == "PLAN_401K":
            # 401(k) produces no instruction and no gateway intent (WP03)
            continue

        side = "BUY" if delta > 0 else "SELL"
        if side == "SELL":
            # No-sale constraint: do not relax (Q3)
            feasible = False
            infeasibility_reason = "Rebalance requires taxable sale — infeasible under no-sale constraint"
            break

        legs.append({
            "account_id": account_id,
            "account_type": account_type,
            "fund_id": fund_id,
            "side": side,
            "amount": abs(delta),
            "instruction_type": "EXCHANGE" if account_type in ("IRA_TRADITIONAL", "IRA_ROTH") else "ORDER",
            "tax_impact": "NONE" if side == "BUY" else "GAIN",
        })

    if not feasible:
        return await _infeasible(session, scope, snapshot_id, mandate.revision, config_hash,
                                 infeasibility_reason or "Infeasible")

    plan = RebalancePlan(
        id=str(uuid.uuid4()),
        scope=scope,
        mandate_revision=mandate.revision,
        snapshot_id=snapshot_id,
        config_hash=config_hash,
        status="DRAFT",
        created_at=datetime.now(timezone.utc),
        feasible=True,
    )
    session.add(plan)
    await session.flush()

    for leg_data in legs:
        leg = RebalanceLeg(
            id=str(uuid.uuid4()),
            plan_id=plan.id,
            **leg_data,
        )
        session.add(leg)

    await session.flush()
    return plan


async def _infeasible(
    session: AsyncSession, scope: str, snapshot_id: str,
    mandate_revision: int, config_hash: str, reason: str,
) -> RebalancePlan:
    plan = RebalancePlan(
        id=str(uuid.uuid4()),
        scope=scope,
        mandate_revision=mandate_revision,
        snapshot_id=snapshot_id,
        config_hash=config_hash,
        status="DRAFT",
        created_at=datetime.now(timezone.utc),
        feasible=False,
        infeasibility_reason=reason,
    )
    session.add(plan)
    await session.flush()
    return plan


async def get_plan_legs(session: AsyncSession, plan_id: str) -> list[RebalanceLeg]:
    from app.models.rebalance import RebalanceLeg as RL
    result = await session.execute(select(RL).where(RL.plan_id == plan_id))
    return list(result.scalars().all())


async def record_manual_evidence(
    session: AsyncSession, plan_id: str, evidence_ref: str
) -> PlanReceipt:
    result = await session.execute(
        select(PlanReceipt).where(PlanReceipt.plan_id == plan_id).limit(1)
    )
    receipt = result.scalar_one_or_none()
    if receipt:
        receipt.evidence_ref = evidence_ref
        receipt.status = "STATEMENT_SUPPORTED"
    else:
        receipt = PlanReceipt(
            id=str(uuid.uuid4()),
            plan_id=plan_id,
            status="STATEMENT_SUPPORTED",
            evidence_ref=evidence_ref,
            recorded_at=datetime.now(timezone.utc),
        )
        session.add(receipt)
    await session.flush()
    return receipt
