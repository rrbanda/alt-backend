"""WP02/03 H1/H2: statements tie out before publication, not at acquisition cost."""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User
from app.models.account import Account
from app.models.holding import Holding
from app.models.rebalance import PlanReceipt
from app.routers.household import get_wealth_receipt
from app.services import book_service, plan_service

D = Decimal
OBSERVED = datetime(2026, 1, 15, tzinfo=UTC)
ROWS = [{"instrument_id": "E", "quantity": "10", "cost_basis": "3", "current_price": "4"}]


@pytest.mark.parametrize("control", [None, D("30"), D("39.999999999999999999")])
async def test_full_import_requires_exact_observed_total(control: Decimal | None) -> None:
    db = AsyncMock(spec=AsyncSession)
    with pytest.raises(ValueError, match="control total"):
        await book_service.stage_import(
            db, "s", "a", "f", "digest", "FULL", OBSERVED, control, ROWS
        )
    db.add.assert_not_called()


async def test_confirm_binds_staged_rows_and_scope(db: AsyncSession) -> None:
    db.add(Account(id="a", scope="s", name="IRA", type="IRA_TRADITIONAL"))
    await db.flush()
    snap = await book_service.stage_import(
        db, "s", "a", "source", "digest", "FULL", OBSERVED, D("40"), ROWS
    )
    with pytest.raises(ValueError, match="Account not found"):
        await book_service.confirm_import(
            db, snap.id, ROWS, scope="foreign", account_id="a", expected_prior_id=None
        )
    with pytest.raises(ValueError, match="staged statement"):
        await book_service.confirm_import(
            db,
            snap.id,
            [dict(ROWS[0], instrument_id="C")],
            scope="s",
            account_id="a",
            expected_prior_id=None,
        )
    assert not snap.matched
    for _ in range(2):
        await book_service.confirm_import(
            db, snap.id, ROWS, scope="s", account_id="a", expected_prior_id=None
        )
    assert snap.matched
    assert await db.scalar(select(func.count()).select_from(Holding)) == 1


async def test_h1_actual_planner_does_not_double_count_ira_cash(db: AsyncSession) -> None:
    db.add(Account(id="ira", scope="s", name="IRA", type="IRA_TRADITIONAL"))
    await db.flush()
    rows = [
        {
            "instrument_id": "cash",
            "quantity": "95000",
            "cost_basis": "1",
            "current_price": "1",
            "classification": "CASH",
        }
    ]
    snapshot = await book_service.stage_import(
        db, "s", "ira", "statement", "digest", "FULL", OBSERVED, D("95000"), rows
    )
    await book_service.confirm_import(
        db, snapshot.id, rows, scope="s", account_id="ira", expected_prior_id=None
    )
    mandate = await plan_service.save_mandate(
        db,
        "s",
        {
            "EQUITY": D(".70"),
            "BOND": D(".25"),
            "CASH": D(".05"),
        },
        D("5"),
        "owner",
    )
    plan = await plan_service.propose_rebalance(
        db,
        "s",
        snapshot.id,
        mandate,
        "ira",
        "IRA_TRADITIONAL",
        {"EQUITY": D("315028"), "BOND": D("32781"), "CASH": D("112000")},
        {"EQUITY": "E", "BOND": "B"},
        D("95000"),
        "frozen",
    )
    assert plan.feasible
    legs = await plan_service.get_plan_legs(db, "s", plan.id)
    assert {leg.fund_id: leg.amount for leg in legs} == {"E": D("6838.30"), "B": D("82171.25")}
    assert await plan_service.get_plan_legs(db, "foreign", plan.id) == []
    # A historical reference-only "supported" receipt is not independent evidence.
    db.add(
        PlanReceipt(
            id="r",
            plan_id=plan.id,
            status="STATEMENT_SUPPORTED",
            evidence_ref="unverified-reference",
            recorded_at=OBSERVED,
        )
    )
    await db.flush()
    for scope, code in (("s", 503), ("foreign", 404)):
        with pytest.raises(HTTPException) as unavailable:
            await get_wealth_receipt(plan.id, User("owner", None, scope), db)
        assert unavailable.value.status_code == code
