from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.research.decisions import digest
from app.research.sec_yoy import VERSION
from app.services.grant_budget import GrantReference
from app.services.sec_handoff import funded_signal_id, validate
from app.services.sec_sessions import entry_window


async def test_filing_binding_survives_repeated_scan_but_not_wrong_account_or_asset(db):
    day = date(2025, 11, 26)
    open_, close = entry_window(day)
    assert open_.date() == date(2025, 11, 28)
    owner = SimpleNamespace(scope="test:scope", id="owner")
    await db.execute(
        text("""INSERT INTO accounts(id,scope,type,name,sync_status) VALUES
          ('taxable','test:scope','TAXABLE','offline','SYNCED')""")
    )
    await db.execute(
        text("INSERT INTO strategies(id,name,version) VALUES ('s','offline',:v)"), {"v": VERSION}
    )
    issuer = "CIK:0000000001"
    filing = "https://www.sec.gov/Archives/edgar/data/1/000000000125000001/0000000001-25-000001-index.htm"
    key = digest([owner.scope, owner.id, "PAPER", "taxable", VERSION, issuer, filing])
    db.add(
        StrategyActivation(
            id="a",
            scope=owner.scope,
            actor=owner.id,
            mode="PAPER",
            account_id="taxable",
            version=VERSION,
            revision=1,
            active=True,
            next_check=open_,
        )
    )
    await db.flush()
    asset = str(uuid4())
    for batch_id in ("archive-a", "archive-b"):
        sid = digest([batch_id, issuer])
        s = dict(signalId=sid, instrumentId=issuer, symbol="EX", eligibility="ACTIONABLE")
        batch = DeskScan(
            id=batch_id,
            scope=owner.scope,
            mode="PAPER",
            session=day,
            created=open_,
            result=dict(strategyVersion=VERSION),
            selections=[s],
            evidence={sid: dict(strategyVersion=VERSION, vetoes=[], citations=[filing, batch_id])},
        )
        db.add(batch)
        await db.flush()
        # The persisted slot is unique. Re-reading the same filing via a different
        # archived snapshot must never change the grant consumption key.
        if batch_id == "archive-a":
            run = ActivationRun(
                id="r",
                activation_id="a",
                version=VERSION,
                revision=1,
                session=day,
                observed=datetime.now(UTC),
                scan_id=batch.id,
                result={},
            )
            db.add(run)
        run.scan_id = batch.id
        run.result = dict(orderDecisions=[dict(eventKey=key, signalId=sid)])
        await db.flush()
        ref = GrantReference("a", 1, key, "r", sid)
        signal = SimpleNamespace(
            id=funded_signal_id(batch.id, sid, asset), display_ticker="EX", instrument_id=asset
        )
        quote = SimpleNamespace(instrument_id=asset, session_open=open_, session_close=close)
        await validate(db, owner, ref, signal, "taxable", quote)
        for account, bad_quote, reason in [
            ("other", quote, "SEC_SCHEDULE_BINDING_MISMATCH"),
            (
                "taxable",
                SimpleNamespace(**(vars(quote) | dict(instrument_id=str(uuid4())))),
                "SEC_FUNDED_SIGNAL_MISMATCH",
            ),
        ]:
            with pytest.raises(HTTPException) as error:
                await validate(db, owner, ref, signal, account, bad_quote)
            assert error.value.detail["error"] == reason
        batch.selections = [s | dict(eligibility="RESEARCH_ONLY")]
        await db.flush()
        with pytest.raises(HTTPException) as blocked:
            await validate(db, owner, ref, signal, "taxable", quote)
        assert blocked.value.detail["error"] == "SEC_FILING_NOT_QUALIFIED"
