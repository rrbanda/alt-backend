"""Disconnected test only. Inputs and retirement evidence below are fixtures."""

import json
import os
from pathlib import Path

from sqlalchemy import text

from app import momentum_worker
from app.config import settings as s
from app.database import engine
from app.research.decisions import digest
from ops.portable import dispatch_fence as f
from ops.portable.broker_retirement import tag


async def install(admin, desk, n, epoch, origin):
    assert s.DATABASE_URL == "postgresql+asyncpg://alt_paper_executor@127.0.0.1/scenario"
    assert not any(
        row.split()[1] == "00000000" for row in Path("/proc/net/route").read_text().splitlines()[1:]
    )
    assert not s.ALPACA_KEY_ID and not s.ALPACA_SECRET_KEY
    s.ALPACA_KEY_ID, s.ALPACA_SECRET_KEY = "fixture-new", "fixture-new-secret"
    async with admin.begin() as db:
        cl, name, oid = (
            await db.execute(
                text("""select (pg_control_system()).system_identifier::text,
            current_database(),oid::text from pg_database where datname=current_database()""")
            )
        ).one()
        assert name == "scenario"
        old, im = (
            await db.execute(
                text("""select id,policy->>'releaseImage' from standing_grants
            where disabled_at is not null and policy ? 'legacyCommissioning' order by issued desc limit 1""")
            )
        ).one()
        os.environ.update(
            LEDGER_SYSTEM_ID=cl,
            LEDGER_NAME=name,
            LEDGER_DB_OID=oid,
            MANDATE_REF=origin,
            RISK_EPOCH_REF=digest(epoch),
        )
        body = dict(
            mode="PAPER",
            phase="PROMOTED",
            scope=s.gate_scope,
            account=n,
            desk=desk,
            cluster=cl,
            database=name,
            dbOid=oid,
            image=s.PAPER_EXECUTOR_IMAGE,
            oldImage=im,
            grant=origin,
            oldGrant=old,
            epoch=digest(epoch),
            broker=dict(
                account=n,
                oldTag=digest("retired-fixture"),
                newTag=tag((s.ALPACA_KEY_ID, s.ALPACA_SECRET_KEY)),
                beforeRef=digest("pre-fixture"),
            ),
        )
        for k, fields in dict(
            retirementApproval=dict(scope="RETIRE_INCUMBENT_ONLY"),
            dbFenceEvidence=dict(oldSessions=0, oldLoginRejected=True),
            runtimeFenceEvidence=dict(oldRestartDisabled=True, oldStreams=0),
            inventoryEvidence=dict(
                oldKeyGET=401,
                newKeyGETs=[200, 200],
                newTag=body["broker"]["newTag"],
                oldTag=body["broker"]["oldTag"],
                orderCapableWorkloads=1,
            ),
            reconciliationEvidence=dict(unresolvedClaims=0, unprotectedPositions=0, cashTied=True),
        ).items():
            item = dict(
                kind=k,
                cluster=cl,
                account=n,
                oldImage=im,
                image=body["image"],
                beforeRef=body["broker"]["beforeRef"],
                result="PASS",
                **fields,
            )
            body[k] = digest(item)
            await db.execute(
                text("insert into portable_fence.evidence(ref,body) values(:r,cast(:b as jsonb))"),
                dict(r=body[k], b=json.dumps(item)),
            )
        body["incidentSet"] = await db.scalar(
            text(
                """select encode(sha256(convert_to(string_agg(proof,',' order by proof),'UTF8')),'hex') from pilot_incident_proofs"""
            )
        )
        await db.execute(
            text("""insert into portable_fence.receipt(account,ref,body)
           values(:n,:r,cast(:b as jsonb))"""),
            dict(n=n, r=digest(body), b=json.dumps(body)),
        )
    lease = await engine.connect()
    assert await lease.scalar(
        text("select pg_try_advisory_lock(hashtextextended('ranked-pilot:'||:n,0))"), dict(n=n)
    )
    pid = await lease.scalar(text("select pg_backend_pid()"))
    await lease.commit()
    checks = []

    async def guard(db, entry):
        result = await f.validate(db, pid, entry=entry)
        checks.append(entry)
        return result

    token = momentum_worker.portable_fence.set(guard)
    return lease, token, checks
