"""AR-005 K4–K8: exercise persisted receipts on a migrated disposable database."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.account import Account
from app.models.book_snapshot import BookSnapshot
from app.models.employer_plan import EmployerPlan, PlanBalanceValue, PlanElection, PlanFund
from app.models.paycheck import PaycheckBatch, PaycheckLine
from app.routers.employer_plans import router
from app.schemas.employer_plan import PayrollObservation, Posting
from app.services import employer_plan_service as service

DAY = date(2026, 4, 1)
SEEN = datetime(2026, 4, 5, tzinfo=UTC)


async def seed(db: AsyncSession) -> None:
    db.add(Account(id="a", scope="test", type="PLAN_401K", name="Alias"))
    await db.flush()
    db.add(
        EmployerPlan(
            id="p",
            scope="test",
            account_id="a",
            provider="Alias",
            plan_name="Plan",
            plan_type="401k",
        )
    )
    await db.flush()
    for fund, fraction in (("stock", ".6"), ("bond", ".4")):
        db.add(
            PlanFund(
                id=fund,
                plan_id="p",
                fund_id=fund,
                display_name=fund,
                asset_class=fund,
                min_increment=Decimal(".01"),
            )
        )
        db.add(
            PlanElection(
                id=fund,
                plan_id="p",
                fund_id=fund,
                fraction=Decimal(fraction),
                effective_date=DAY,
                participant_type="EMPLOYEE",
                source_code="pretax",
                provider_accepted=True,
                evidence_kind="PROVIDER_DOCUMENT",
                evidence_ref="election-a",
            )
        )
    await db.flush()


def leg(fund: str, amount: str, **fields: object) -> Posting:
    return Posting.model_validate(
        {
            "activity_ref": fund,
            "fund_id": fund,
            "activity_kind": "CONTRIBUTION",
            "participant_type": "EMPLOYEE",
            "source_code": "pretax",
            "amount": amount,
            "finalized": True,
            **fields,
        }
    )


def batch(*lines: Posting, **fields: object) -> PayrollObservation:
    return PayrollObservation.model_validate(
        {
            "batch_ref": "first-payroll",
            "revision": 1,
            "payroll_date": DAY,
            "as_of_utc": SEEN,
            "source_completeness": "COMPLETE",
            "evidence_ref": "statement-a",
            "evidence_kind": "PROVIDER_DOCUMENT",
            "source_code": "pretax",
            "payroll_total": "1000",
            "lines": lines,
            **fields,
        }
    )


async def test_k5_k8_replay_then_equal_total_different_funds(db: AsyncSession) -> None:
    await seed(db)
    stock, bond = leg("stock", "600"), leg("bond", "400")
    match = leg(
        "stock", "300", participant_type="EMPLOYER", source_code="match", activity_ref="employer"
    )
    first = await service.record_payroll(db, "test", "p", batch(stock, bond, match))
    replay = await service.record_payroll(db, "test", "p", batch(match, stock, bond, stock))
    assert replay.id == first.id
    assert first.verdict == "POSTING_MATCHED"
    assert await db.scalar(select(func.count()).select_from(PaycheckLine)) == 3
    with pytest.raises(service.EvidenceConflict):
        await service.record_payroll(db, "test", "p", batch(leg("stock", "1000")))
    corrected = await service.record_payroll(
        db, "test", "p", batch(leg("stock", "1000"), match, revision=2, evidence_ref="corrected-a")
    )
    assert corrected.prior_receipt_id == first.id
    assert corrected.verdict == "POSTING_DISCREPANCY"
    assert corrected.observed_usd == {"bond": "0", "stock": "1000"}
    assert corrected.expected_usd and Decimal(corrected.expected_usd["bond"]) == 400
    await db.refresh(first)
    assert first.verdict == "POSTING_MATCHED"
    assert await db.scalar(select(func.count()).select_from(PaycheckBatch)) == 2


def test_conflicting_election_or_unknown_residual_withholds_verdict() -> None:
    """A matching total cannot override an ambiguous election or plan rounding."""
    observation = batch(leg("stock", "601"), leg("bond", "400"), payroll_total="1001")
    receipt = PaycheckBatch(**observation.model_dump(exclude={"lines"}))
    elections = [
        PlanElection(
            participant_type="EMPLOYEE",
            fund_id=fund,
            source_code="pretax",
            fraction=fraction,
            evidence_ref="record",
            evidence_kind="PROVIDER_DOCUMENT",
            provider_accepted=True,
            effective_date=DAY,
        )
        for fund, fraction in (("stock", Decimal(".6")), ("bond", Decimal(".4")))
    ]
    result = service._adjudicate(
        receipt, list(observation.lines), elections, {"stock": Decimal(1), "bond": Decimal(1)}
    )
    assert result == ("NEEDS_EVIDENCE", "PLAN_ROUNDING_RULE_REQUIRED")
    elections[0].evidence_ref = "competing-record"
    result = service._adjudicate(
        receipt,
        list(observation.lines),
        elections,
        {"stock": Decimal(".01"), "bond": Decimal(".01")},
    )
    assert result == ("NEEDS_EVIDENCE", "AMBIGUOUS_OR_INCOMPLETE_ELECTION")


async def test_k4_k6_k7_trust_partial_and_actual_amount(db: AsyncSession) -> None:
    await seed(db)
    stock, bond = leg("stock", "480"), leg("bond", "320")
    cases = [
        (batch(stock, bond, source_code=None), "NEEDS_EVIDENCE"),
        (batch(stock, bond, payroll_date=None), "NEEDS_EVIDENCE"),
        (batch(stock, bond, payroll_date=date(2026, 3, 30)), "NEEDS_EVIDENCE"),
        (batch(stock, bond, evidence_kind="USER_ENTERED"), "NEEDS_EVIDENCE"),
        (batch(stock, leg("bond", "320", source_code=None)), "NEEDS_EVIDENCE"),
        (batch(stock, leg("bond", "320", activity_ref=None)), "NEEDS_EVIDENCE"),
        (batch(stock, source_completeness="PARTIAL"), "AWAITING_POSTING"),
        (batch(), "AWAITING_POSTING"),
        (batch(stock, leg("bond", "320", finalized=False)), "AWAITING_POSTING"),
        (batch(stock, bond), "NEEDS_EVIDENCE"),  # 800 does not reconcile to 1000
        (batch(stock, bond, payroll_total="800"), "POSTING_MATCHED"),
    ]
    for index, (item, verdict) in enumerate(cases):
        receipt = await service.record_payroll(
            db, "test", "p", item.model_copy(update={"batch_ref": f"payroll-{index}"})
        )
        assert receipt.verdict == verdict
    election = await db.get(PlanElection, "stock")
    assert election
    election.provider_accepted = False
    await db.flush()
    assert (await service.record_payroll(db, "test", "p", batch(stock, bond))).verdict == (
        "NEEDS_EVIDENCE"
    )


async def test_balance_comparison_http_and_scope(db: AsyncSession) -> None:
    await seed(db)
    db.add(
        BookSnapshot(
            id="s",
            scope="test",
            account_id="a",
            source_id="doc",
            file_digest="d",
            snapshot_type="FULL",
            as_of_utc=SEEN,
            received_utc=SEEN,
            effective_utc=SEEN,
            control_total=Decimal("100000"),
            matched=True,
        )
    )
    await db.flush()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_auth] = lambda: User("owner", None, "test")
    url = "/employer-plans/p/comparisons"
    payload = {
        "snapshotId": "s",
        "targetWeights": {"stock": "0.60", "bond": "0.40"},
        "menuEvidenceRef": "menu",
        "assumptions": [],
    }
    headers = {"Idempotency-Key": "compare-1"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://app") as client:
        assert (await client.get(url)).status_code == 405
        assert (await client.post(url, json=payload, headers=headers)).status_code == 409
        for fund, usd in (("stock", 66000), ("bond", 34000)):
            db.add(
                PlanBalanceValue(
                    snapshot_id="s",
                    plan_id="p",
                    menu_ref="menu",
                    asset_class=fund,
                    fund_id=fund,
                    market_value_usd=Decimal(usd),
                )
            )
        await db.flush()
        response = await client.post(url, json=payload, headers=headers)
        assert response.status_code == 201, response.text
        comparison = response.json()
        from app.models.employer_plan import PlanComparison
        stored = await db.get(PlanComparison, comparison["comparisonId"])
        assert Decimal(stored.result["differenceUsd"]["bond"]) == 6000
        assert Decimal(stored.result["differenceUsd"]["stock"]) == -6000
        assert not comparison["options"] and comparison["missingEvidence"]
        assert (await client.post(url, json=payload, headers=headers)).json() == comparison
        selection = f"/plan-comparisons/{comparison['comparisonId']}/select"
        choice = {"expectedRevision": 1, "option": "CORRECT_NOW"}
        assert (await client.post(selection, headers=headers, json=choice)).status_code == 409
        assert (await client.post("/employer-plans/p/imports")).status_code == 422
        app.dependency_overrides[require_auth] = lambda: User("other", None, "another-scope")
        assert (await client.get("/employer-plans/p/menu")).status_code == 404
        assert (await client.get("/employer-plans/p/elections")).status_code == 404
        assert (await client.post(url, json=payload, headers=headers)).status_code == 404
        assert (await client.post(selection, headers=headers, json=choice)).status_code == 404
        terms = dict(baseSnapshotId=None, sourceRef="doc", sourceDigest="a"*64,
                     observedDate="2026-01-01", timezone="UTC", currency="USD", kind="FULL",
                     cashTreatment="INCLUDED_IN_ROWS", controlTotalUsd="0", rows=[])
        assert (await client.post("/employer-plans/p/imports", json=terms, headers=headers)).status_code == 404
        assert (await client.post("/plan-imports/missing/confirm", json={"expectedRevision": 1},
                                  headers=headers)).status_code == 404
        assert (await client.post("/plan-decisions/missing/evidence")).status_code == 404
        assert (await client.get("/plan-decisions/missing/receipt")).status_code == 404
