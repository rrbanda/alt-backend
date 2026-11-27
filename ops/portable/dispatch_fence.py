"""AR-004: mandatory checks inside the credential boundary, before any dispatch."""

import hmac
import os
import re

from sqlalchemy import text

from app.config import settings as s
from app.research.decisions import digest
from app.services import pilot_risk_epoch, standing_worker_identity, strategy_catalog
from ops.portable.broker_retirement import tag


def require(ok):
    if not ok:
        raise ValueError("BLOCKED_CROSS_CLUSTER_WRITER_FENCE_UNQUALIFIED")


EVIDENCE = (
    "retirementApproval",
    "dbFenceEvidence",
    "runtimeFenceEvidence",
    "inventoryEvidence",
    "reconciliationEvidence",
)


def verify_evidence(b, records):
    """Exact operator-attested evidence, not digest-shaped release parameters."""
    for kind in EVIDENCE:
        item = records.get(b[kind])
        require(
            item
            and digest(item) == b[kind]
            and item["kind"] == kind
            and item["cluster"] == b["cluster"]
            and item["account"] == b["account"]
            and item["oldImage"] == b["oldImage"]
            and item["image"] == b["image"]
            and item["beforeRef"] == b["broker"]["beforeRef"]
            and item["result"] == "PASS"
        )
    require(records[b["retirementApproval"]]["scope"] == "RETIRE_INCUMBENT_ONLY")
    require(
        records[b["dbFenceEvidence"]]["oldSessions"] == 0
        and records[b["dbFenceEvidence"]]["oldLoginRejected"] is True
    )
    require(
        records[b["runtimeFenceEvidence"]]["oldRestartDisabled"] is True
        and records[b["runtimeFenceEvidence"]]["oldStreams"] == 0
    )
    inv = records[b["inventoryEvidence"]]
    require(
        inv["oldKeyGET"] == 401
        and inv["newKeyGETs"] == [200, 200]
        and inv["newTag"] == b["broker"]["newTag"]
        and inv["oldTag"] == b["broker"]["oldTag"]
        and inv["orderCapableWorkloads"] == 1
    )
    rec = records[b["reconciliationEvidence"]]
    require(
        rec["unresolvedClaims"] == 0
        and rec["unprotectedPositions"] == 0
        and rec["cashTied"] is True
    )


def packet(ref, b, env, keytag):
    require(
        digest(b) == ref
        and b["mode"] == "PAPER"
        and b["phase"] == "PROMOTED"
        and b["cluster"] == env["LEDGER_SYSTEM_ID"]
        and b["dbOid"] == env["LEDGER_DB_OID"]
        and b["database"] == env["LEDGER_NAME"]
        and b["epoch"] == env["RISK_EPOCH_REF"]
        and b["account"] == env["MOMENTUM_VALIDATION_ACCOUNT_ID"]
        and b["image"] == env["PAPER_EXECUTOR_IMAGE"]
        and b["grant"] == env["MANDATE_REF"]
        and b["oldGrant"] != b["grant"]
        and b["oldImage"] != b["image"]
        and b["broker"]["account"] == b["account"]
        and b["broker"]["oldTag"] != b["broker"]["newTag"]
        and hmac.compare_digest(b["broker"]["newTag"], keytag)
    )
    for k in (
        "grant",
        "oldGrant",
        "retirementApproval",
        "dbFenceEvidence",
        "runtimeFenceEvidence",
        "inventoryEvidence",
        "incidentSet",
        "reconciliationEvidence",
    ):
        require(re.fullmatch("[0-9a-f]{64}", b[k]))
    for k in ("beforeRef", "oldTag", "newTag"):
        require(re.fullmatch("[0-9a-f]{64}", b["broker"][k]))


async def validate(db, pid, *, entry):
    await standing_worker_identity.verify(db)
    require(
        s.ENVIRONMENT == "paper"
        and s.TRADING_MODE == "PAPER"
        and s.BOT_MODE == "PAPER"
        and s.ALPACA_BASE_URL.rstrip("/") == "https://paper-api.alpaca.markets"
    )
    n = s.MOMENTUM_VALIDATION_ACCOUNT_ID
    require(s.PAPER_EXECUTOR_IMAGE == os.environ["PAPER_EXECUTOR_IMAGE"])
    identity = (
        await db.execute(
            text("""select (pg_control_system()).system_identifier::text,
        current_database(),oid::text from pg_database where datname=current_database()""")
        )
    ).one()
    require(
        tuple(identity)
        == (os.environ["LEDGER_SYSTEM_ID"], os.environ["LEDGER_NAME"], os.environ["LEDGER_DB_OID"])
    )
    require(
        not await db.scalar(
            text("""select has_any_column_privilege('portable_fence.receipt','INSERT,UPDATE')
            or has_table_privilege('portable_fence.receipt','DELETE,TRUNCATE,TRIGGER')
            or has_schema_privilege('portable_fence','CREATE')""")
        )
    )
    row = (
        await db.execute(
            text(
                "select ref,body from portable_fence.receipt where account=:n "
                "order by seq desc limit 1"
            ),
            {"n": n},
        )
    ).one_or_none()
    require(row is not None)
    b = row.body
    packet(row.ref, b, os.environ, tag((s.ALPACA_KEY_ID, s.ALPACA_SECRET_KEY)))
    records = (
        await db.execute(
            text(
                "select ref,body from portable_fence.evidence where ref=any(cast(:refs as text[]))"
            ),
            dict(refs=[b[k] for k in EVIDENCE]),
        )
    ).all()
    verify_evidence(b, dict(records))
    require(
        await db.scalar(
            text(
                """select encode(sha256(convert_to(string_agg(proof,',' order by proof),'UTF8')),'hex') from pilot_incident_proofs"""
            )
        )
        == b["incidentSet"]
    )
    grant = (
        await db.execute(
            text("""select g.policy,g.disabled_at,e.generation from standing_grants g
        join pilot_pending_consents c on c.ref=g.id and c.body=g.policy
          and (c.native,c.desk,c.scope,c.generation)=(g.native,g.desk,g.scope,g.generation)
        join paper_validation_epochs e on e.scope=g.scope
        where g.id=:r and g.native=:n and g.scope=:s and c.issuer='alt_paper_control'
        and exists(select from standing_grants old where old.id=:old
          and old.native=:n and old.scope=g.scope
          and old.policy->>'releaseImage'=:oldImage and old.disabled_at is not null)"""),
            dict(r=b["grant"], n=n, s=s.gate_scope, old=b["oldGrant"], oldImage=b["oldImage"]),
        )
    ).one_or_none()
    require(
        grant is not None
        and digest(grant.policy) == b["grant"]
        and grant.policy["releaseImage"] == b["image"]
        and grant.policy["account"] == n
        and grant.policy["desk"] == b["desk"]
        and grant.policy["mode"] == "PAPER"
        and grant.policy.get("version") in strategy_catalog.execution_registry()
    )
    if entry:
        require(
            grant.disabled_at is None
            and grant.policy["generation"] == grant.generation
            and not await db.scalar(
                text("select exists(select from pilot_pending_revocations where ref=:r)"),
                {"r": b["grant"]},
            )
        )
    base = await pilot_risk_epoch.load(db, s.gate_scope, b["desk"], n)
    require(base and digest(base) == b["epoch"])
    if pid is not None:
        require(
            await db.scalar(
                text("""select exists(select from pg_locks where pid=:pid and locktype='advisory'
       and granted and objsubid=1
       and database=(select oid from pg_database where datname=current_database())
       and classid::bigint=(hashtextextended('ranked-pilot:'||:n,0)>>32 & 4294967295)
       and objid::bigint=(hashtextextended('ranked-pilot:'||:n,0)&4294967295))"""),
                dict(n=n, pid=pid),
            )
        )
    return b
