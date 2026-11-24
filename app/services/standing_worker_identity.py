"""Reject a standing worker DB login capable of writing owner authority."""

from sqlalchemy import text

from app.config import settings


async def verify(db):
    if any(
        (
            settings.PAPER_CLI_OWNER_VERIFIER,
            settings.DESK_ASSERTION_SECRET,
            settings.NEXTAUTH_SECRET,
            settings.PAPER_SERVICE_KEY_DIR,
        )
    ):
        raise ValueError("EXECUTOR_HAS_CONTROL_CREDENTIALS")
    # Require a direct login, not SET ROLE from a more privileged session.
    # No role memberships (including NOINHERIT), ownership, grant options via
    # DDL, column-level writes, or accessible application SECURITY DEFINERs.
    ok = await db.scalar(
        text("""
        select current_user=session_user and current_user='alt_paper_executor'
          and not (rolsuper or rolcreaterole or rolcreatedb or rolreplication or rolbypassrls)
          and not exists(select 1 from pg_auth_members where member=r.oid)
          and not has_database_privilege(current_database(),'CREATE')
          and not has_schema_privilege('public','CREATE')
          and has_column_privilege('public.paper_executor_stops','alert_id','INSERT')
          and has_column_privilege('public.paper_executor_stops','position_id','INSERT')
          and not has_any_column_privilege('public.paper_executor_stops','UPDATE')
          and not has_table_privilege('public.paper_executor_stops','DELETE,TRUNCATE,TRIGGER')
          and exists(select 1 from pg_trigger where tgrelid='public.paper_executor_stops'::regclass
            and tgfoid='public.apply_executor_stop()'::regprocedure and tgenabled in ('O','A'))
          and not exists(select 1 from pg_attribute a where a.attrelid in
              ('public.accounts'::regclass,'public.trading_gates'::regclass)
              and a.attnum>0 and not a.attisdropped and a.attname<>'executor_lock'
              and has_column_privilege(a.attrelid,a.attnum,'INSERT,UPDATE,REFERENCES'))
          and not exists(select 1 from unnest(array['public.accounts','public.trading_gates']) as a(t)
              where has_table_privilege(t,'DELETE,TRUNCATE,TRIGGER'))
          and not exists(select 1 from pg_catalog.pg_class c
              where c.relnamespace='public'::regnamespace and c.relowner=r.oid)
          and not exists(select 1 from pg_proc f join pg_namespace n on n.oid=f.pronamespace
              where n.nspname not in ('pg_catalog','information_schema')
                and (f.proowner=r.oid or (f.prosecdef and has_function_privilege(f.oid,'EXECUTE'))))
          and not exists(select 1 from unnest(array['public.standing_grants','public.standing_sleeves',
                'public.paper_validation_epochs','public.mandates']) as a(t)
              where has_any_column_privilege(t,'INSERT,UPDATE,REFERENCES')
                 or has_table_privilege(t,'DELETE,TRUNCATE,TRIGGER'))
        from pg_roles r where rolname=current_user
    """)
    )
    if ok is not True:
        raise ValueError("ISOLATED_EXECUTOR_DATABASE_LOGIN_REQUIRED")
    if settings.PAPER_SUCCESSOR_WORKER and not await db.scalar(
        text("""select
        has_column_privilege('mechanical_claims_v2','command','INSERT')
        and not has_column_privilege('mechanical_claims_v2','claimed_at','INSERT')
        and not exists(select 1 from unnest(array['mechanical_pairs_v2','mechanical_authority_v2',
            'mechanical_revocations_v2','mechanical_check_claims','mechanical_check_results']) t
            where has_any_column_privilege(t,'INSERT,UPDATE,REFERENCES')
            or has_table_privilege(t,'DELETE,TRUNCATE,TRIGGER'))
        and not has_any_column_privilege('mechanical_claims_v2','UPDATE,REFERENCES')
        and not has_table_privilege('mechanical_claims_v2','DELETE,TRUNCATE,TRIGGER')""")
    ):
        raise ValueError("SUCCESSOR_EXECUTOR_LOGIN_UNQUALIFIED")
