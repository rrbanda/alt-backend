"""AR-004: external-ledger pre-promotion gate. Cannot create consent or dispatch."""

import asyncio
import json
import os
from pathlib import Path

import asyncpg


async def probe():
    e = os.environ
    db = await asyncpg.connect(
        host=e["LEDGER_HOST"],
        port=int(e["LEDGER_PORT"]),
        database=e["LEDGER_NAME"],
        user="alt_portable_audit",
        password=Path("/run/secrets/audit_db").read_text().strip(),
        timeout=5,
        server_settings={
            "application_name": "portable-read-only-probe",
            "statement_timeout": "5000",
        },
    )
    try:
        async with db.transaction(readonly=True, isolation="repeatable_read"):
            if not await db.fetchval("""select current_user=session_user and current_user='alt_portable_audit'
                and not (rolsuper or rolcreatedb or rolcreaterole or rolreplication or rolbypassrls)
                and not exists(select from pg_auth_members where member=r.oid)
                and not exists(select from pg_class c where c.relnamespace='public'::regnamespace
                  and c.relkind in ('r','p','v') and (has_any_column_privilege(c.oid,'INSERT,UPDATE')
                  or has_table_privilege(c.oid,'DELETE,TRUNCATE')))
                from pg_roles r where rolname=current_user"""):
                raise ValueError("READ_ONLY_LOGIN_REQUIRED")
            identity = await db.fetchrow("""select (pg_control_system()).system_identifier::text as cluster,
                current_database() as database,oid::text as oid from pg_database where datname=current_database()""")
            if list(identity) != [e["LEDGER_SYSTEM_ID"], e["LEDGER_NAME"], e["LEDGER_DB_OID"]]:
                raise ValueError("AUTHORITATIVE_CLUSTER_OR_DATABASE_CHANGED")
            if (
                await db.fetchval("select version_num from alembic_version")
                != "0063_protected_legacy"
            ):
                raise ValueError("SCHEMA_CHANGED")
            rows = await db.fetch("""select e.ref,e.native,g.id,g.policy->>'releaseImage' as image
              from pilot_risk_epochs e join standing_grants g using(scope,desk,native)
              join paper_validation_epochs x on x.scope=e.scope and x.generation=g.generation
              join pilot_pending_consents c on c.ref=g.id and c.body=g.policy
                and (c.native,c.scope,c.desk,c.generation)=(g.native,g.scope,g.desk,g.generation)
              where e.scope='paper:local-strategy-shadow' and g.disabled_at is null
              and c.issuer='alt_paper_control' and g.policy->>'mode'='PAPER'
              and g.policy->>'version'='ALT-MOM-01.1.0.0'
              and g.policy->>'account'=e.native and not exists(select from pilot_pending_revocations v where v.ref=g.id)""")
            if len(rows) != 1 or list(rows[0]) != [
                e["RISK_EPOCH_REF"],
                e["PAPER_ACCOUNT_ID"],
                e["INCUMBENT_GRANT"],
                e["INCUMBENT_IMAGE"],
            ]:
                raise ValueError("INCUMBENT_AUTHORITY_OR_EPOCH_CHANGED")
            lock = await db.fetchval(
                """select count(*) from pg_locks where locktype='advisory' and granted
              and database=(select oid from pg_database where datname=current_database())
              and objsubid=1 and classid::bigint=(hashtextextended('ranked-pilot:'||$1,0)>>32 & 4294967295)
              and objid::bigint=(hashtextextended('ranked-pilot:'||$1,0) & 4294967295)""",
                rows[0]["native"],
            )
            if lock != 1 or await db.fetchval(
                "select pg_try_advisory_xact_lock(hashtextextended('ranked-pilot:'||$1,0))",
                rows[0]["native"],
            ):
                raise ValueError("INCUMBENT_LEASE_NOT_EXCLUSIVE")
            audit = await db.fetchval(
                """select encode(sha256(convert_to(string_agg(proof,',' order by proof),'UTF8')),'hex') from pilot_incident_proofs"""
            )
            if audit != e["INCIDENT_SET_REF"]:
                raise ValueError("INCIDENT_HISTORY_CHANGED")
            return dict(
                **dict(identity),
                schema="0063_protected_legacy",
                epoch=rows[0]["ref"],
                grant=rows[0]["id"],
                leases=lock,
                competingAcquire=False,
                incidentSet=audit,
                claims=await db.fetchval("select count(*) from momentum_writes"),
                positions=await db.fetchval("select count(*) from momentum_run_positions"),
                state="LEDGER_VERIFIED_ENTRIES_DISABLED",
            )
    finally:
        await db.close()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(probe())))
