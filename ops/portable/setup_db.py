"""Combined migration + DB role setup — runs at container startup, exits.

Replaces the separate migrate and init-db compose services.
Runs alembic upgrade head, then creates application roles and applies grants.
Uses quote_literal() for safe password handling — no psql required.
Idempotent: safe to run on every container restart.
"""
import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger(__name__)


def _read_secret(name: str) -> str:
    p = Path(f"/run/secrets/{name}")
    if p.is_file():
        v = p.read_text().strip()
        if not v:
            raise SystemExit(f"SECRET_EMPTY: /run/secrets/{name}")
        return v
    env_key = name.upper().replace("-", "_")
    v = os.environ.get(env_key, "")
    if not v:
        raise SystemExit(f"SECRET_MISSING: neither /run/secrets/{name} nor {env_key}")
    return v


async def _setup_roles(engine, roles: list[tuple[str, str]]) -> None:
    """Create or update application roles, then apply grants.

    Uses PostgreSQL quote_literal() so passwords are safely quoted
    even if they contain special characters. No string formatting of
    password values in Python code.
    """
    async with engine.begin() as conn:
        for role, password in roles:
            # quote_literal() returns the value properly escaped for SQL
            quoted = (await conn.execute(
                text("SELECT quote_literal(:pw)"), {"pw": password}
            )).scalar_one()

            await conn.execute(text(f"""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{role}') THEN
                        EXECUTE 'CREATE ROLE {role} LOGIN NOINHERIT '
                            || 'NOSUPERUSER NOCREATEDB NOCREATEROLE '
                            || 'NOREPLICATION NOBYPASSRLS PASSWORD '
                            || {quoted};
                        RAISE NOTICE 'Created role: {role}';
                    ELSE
                        EXECUTE 'ALTER ROLE {role} PASSWORD ' || {quoted};
                        RAISE NOTICE 'Updated password: {role}';
                    END IF;
                END $$
            """))

        # Grants — idempotent
        await conn.execute(text("""
            GRANT USAGE ON SCHEMA public
                TO alt_paper_executor, alt_paper_reader, alt_paper_control;

            -- Reader: read-only on all public tables
            GRANT SELECT ON ALL TABLES IN SCHEMA public TO alt_paper_reader;

            -- Executor: full access to ORB tables
            GRANT SELECT, INSERT, UPDATE ON
                public.orb_sessions,
                public.orb_universe,
                public.orb_volume_baseline,
                public.orb_opening_ranges,
                public.orb_signals,
                public.orb_positions,
                public.orb_reservations,
                public.orb_commands
                TO alt_paper_executor;

            GRANT USAGE ON SEQUENCE
                public.orb_universe_id_seq,
                public.orb_volume_baseline_id_seq
                TO alt_paper_executor;

            -- Intelligence attribution table (migration 0067)
            GRANT SELECT, INSERT, UPDATE ON public.orb_decision_attribution
                TO alt_paper_executor;
            GRANT SELECT ON public.orb_decision_attribution TO alt_paper_reader;
        """))

    log.info("DB roles and grants applied")


async def main() -> None:
    # 1. Run alembic migrations
    log.info("Running alembic upgrade head …")
    result = subprocess.run(
        ["alembic", "upgrade", "head"],
        capture_output=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"MIGRATION_FAILED exit_code={result.returncode}")
    log.info("Migrations complete")

    # 2. Read credentials
    db_admin = _read_secret("db_admin")
    executor_pass = _read_secret("executor_db")
    reader_pass = _read_secret("read_db")

    db_host = os.environ.get("POSTGRES_HOST", "db")
    db_name = os.environ.get("POSTGRES_DB", "observer")
    url = f"postgresql+asyncpg://postgres:{db_admin}@{db_host}/{db_name}"

    engine = create_async_engine(url, pool_size=1, pool_pre_ping=True)
    try:
        # 3. Verify migration version
        async with engine.connect() as conn:
            ver = (await conn.execute(
                text("SELECT version_num FROM alembic_version")
            )).scalar_one()
        log.info("Schema version: %s", ver)
        if ver != "0067_intelligence_attribution":
            raise SystemExit(
                f"UNEXPECTED_SCHEMA expected=0067_intelligence_attribution got={ver}"
            )

        # 4. Create / update roles and grants
        await _setup_roles(engine, [
            ("alt_paper_executor", executor_pass),
            ("alt_paper_reader",   reader_pass),
            ("alt_paper_control",  executor_pass),  # shares executor credentials
        ])

    finally:
        await engine.dispose()

    log.info("setup_db complete — ready for service startup")


if __name__ == "__main__":
    asyncio.run(main())
