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

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.book_snapshot import BookSnapshot
from app.models.mandate import Mandate
from app.models.rebalance import RebalanceLeg, RebalancePlan


async def get_latest_mandate(session: AsyncSession, scope: str) -> Mandate | None:
    result = await session.execute(
        select(Mandate).where(Mandate.scope == scope).order_by(Mandate.revision.desc()).limit(1)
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
        confirmed_at=datetime.now(UTC),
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
    fund_menu: dict[str, str],  # asset_class → fund_id
    available_cash: Decimal,
    config_hash: str,
) -> RebalancePlan:
    """
    Deterministic planner. Same inputs → same legs every time.
    401(k) accounts: no instructions, no gateway intent.
    Infeasible when required fund missing from menu.
    UNKNOWN holdings excluded from allocation (Q3, H3).
    """
    targets: dict[str, Decimal] = {k: Decimal(v) for k, v in json.loads(mandate.targets).items()}
    current = await session.scalar(
        select(BookSnapshot.id)
        .join(Account)
        .where(
            Account.id == account_id,
            Account.type == account_type,
            Account.scope == scope,
            BookSnapshot.scope == scope,
            BookSnapshot.id == snapshot_id,
            BookSnapshot.snapshot_type == "FULL",
            BookSnapshot.matched.is_(True),
            BookSnapshot.superseded_by.is_(None),
        )
    )
    if current is None or mandate.scope != scope:
        raise ValueError("Current scoped account snapshot and mandate required")
    # holdings contains household totals, including cash. Available cash is only
    # the spendable subset in the selected funding account, not additional wealth.
    if (
        not targets
        or sum(targets.values()) != 1
        or any(v < 0 for v in targets.values())
        or any(v < 0 for v in holdings.values())
        or holdings.get("UNKNOWN", Decimal(0)) != 0
        or not holdings.keys() <= targets.keys() | {"UNKNOWN"}
        or not 0 <= available_cash <= holdings.get("CASH", Decimal(0))
    ):
        return await _infeasible(
            session,
            scope,
            snapshot_id,
            mandate.revision,
            config_hash,
            "Complete classified holdings and confirmed targets required",
        )
    total_equity = sum(holdings.values(), Decimal(0))
    if total_equity <= 0:
        return await _infeasible(
            session,
            scope,
            snapshot_id,
            mandate.revision,
            config_hash,
            "No classifiable assets — cannot plan",
        )

    legs: list[dict[str, Any]] = []
    feasible = True
    infeasibility_reason: str | None = None

    for asset_class, target_frac in targets.items():
        if asset_class == "CASH":
            continue  # Cash is the residual after replaying funded exchanges.
        target_usd = total_equity * target_frac
        current_usd = holdings.get(asset_class, Decimal("0"))
        delta = target_usd - current_usd

        if abs(delta) == 0:
            continue

        fund_id = fund_menu.get(asset_class)
        if fund_id is None:
            feasible = False
            infeasibility_reason = f"Fund for {asset_class} not in menu — infeasible"
            break

        if account_type == "PLAN_401K":
            feasible = False
            infeasibility_reason = "Employer-plan funding path is not qualified"
            break

        side = "BUY" if delta > 0 else "SELL"
        if side == "SELL":
            # No-sale constraint: do not relax (Q3)
            feasible = False
            infeasibility_reason = (
                "Rebalance requires taxable sale — infeasible under no-sale constraint"
            )
            break

        legs.append(
            {
                "account_id": account_id,
                "account_type": account_type,
                "fund_id": fund_id,
                "side": side,
                "amount": abs(delta),
                "instruction_type": "EXCHANGE"
                if account_type in ("IRA_TRADITIONAL", "IRA_ROTH")
                else "ORDER",
                "tax_impact": "NONE" if side == "BUY" else "GAIN",
            }
        )

    if sum(leg["amount"] for leg in legs) > available_cash:
        feasible = False
        infeasibility_reason = "Required exchanges exceed available account cash"
    if not feasible:
        return await _infeasible(
            session,
            scope,
            snapshot_id,
            mandate.revision,
            config_hash,
            infeasibility_reason or "Infeasible",
        )

    plan = RebalancePlan(
        id=str(uuid.uuid4()),
        scope=scope,
        mandate_revision=mandate.revision,
        snapshot_id=snapshot_id,
        config_hash=config_hash,
        status="DRAFT",
        created_at=datetime.now(UTC),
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
    session: AsyncSession,
    scope: str,
    snapshot_id: str,
    mandate_revision: int,
    config_hash: str,
    reason: str,
) -> RebalancePlan:
    plan = RebalancePlan(
        id=str(uuid.uuid4()),
        scope=scope,
        mandate_revision=mandate_revision,
        snapshot_id=snapshot_id,
        config_hash=config_hash,
        status="DRAFT",
        created_at=datetime.now(UTC),
        feasible=False,
        infeasibility_reason=reason,
    )
    session.add(plan)
    await session.flush()
    return plan


async def get_plan_legs(session: AsyncSession, scope: str, plan_id: str) -> list[RebalanceLeg]:
    result = await session.execute(
        select(RebalanceLeg)
        .join(RebalancePlan)
        .join(Account, Account.id == RebalanceLeg.account_id)
        .where(
            RebalancePlan.scope == scope, Account.scope == scope, RebalanceLeg.plan_id == plan_id
        )
        .order_by(RebalanceLeg.id)
    )
    return list(result.scalars().all())
