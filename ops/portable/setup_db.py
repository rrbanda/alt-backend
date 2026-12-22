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
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger(__name__)


def _read_secret(*candidates: str) -> str:
    """Try each candidate secret file name in order; return first found."""
    for name in candidates:
        p = Path(f"/run/secrets/{name}")
        if p.is_file():
            v = p.read_text().strip()
            if not v:
                raise SystemExit(f"SECRET_EMPTY: /run/secrets/{name}")
            return v
    # Last fallback: env var derived from first candidate name
    env_key = candidates[0].upper().replace("-", "_")
    v = os.environ.get(env_key, "")
    if not v:
        raise SystemExit(f"SECRET_MISSING: tried {candidates} and {env_key}")
    return v


async def _setup_roles(engine, roles: list[tuple[str, str]]) -> None:
    """Create or update application roles, then apply grants.

    Uses SELECT quote_literal() to get a properly single-quoted password
    string that can be safely embedded in DDL statements. PostgreSQL DDL
    does not support parameterized placeholders ($1 etc.) so we use
    quote_literal() as the escaping mechanism instead.
    """
    async with engine.begin() as conn:
        for role, password in roles:
            # quote_literal() returns the value already wrapped in single quotes,
            # e.g. quote_literal("abc") → 'abc'   quote_literal("it's") → 'it''s'
            # We embed this directly in DDL so the password is correctly quoted.
            quoted_pw = (await conn.execute(
                text("SELECT quote_literal(:pw)"), {"pw": password}
            )).scalar_one()

            exists = (await conn.execute(
                text("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=:r)"),
                {"r": role}
            )).scalar_one()

            if not exists:
                await conn.execute(text(
                    f"CREATE ROLE {role} LOGIN NOINHERIT "
                    f"NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    f"NOREPLICATION NOBYPASSRLS PASSWORD {quoted_pw}"
                ))
                log.info("Created role: %s", role)
            else:
                await conn.execute(text(
                    f"ALTER ROLE {role} PASSWORD {quoted_pw}"
                ))
                log.info("Updated password: %s", role)

        # Grants — asyncpg requires one statement per execute() call
        grants = [
            "GRANT USAGE ON SCHEMA public TO alt_paper_executor, alt_paper_reader, alt_paper_control",
            "GRANT SELECT ON ALL TABLES IN SCHEMA public TO alt_paper_reader",
            "GRANT SELECT, INSERT, UPDATE ON public.orb_sessions, public.orb_universe, public.orb_volume_baseline, public.orb_opening_ranges, public.orb_signals, public.orb_positions, public.orb_reservations, public.orb_commands, public.orb_premarket_scans TO alt_paper_executor",
            "GRANT USAGE ON SEQUENCE public.orb_universe_id_seq, public.orb_volume_baseline_id_seq TO alt_paper_executor",
            "GRANT SELECT, INSERT, UPDATE ON public.orb_decision_attribution TO alt_paper_executor",
            "GRANT SELECT ON public.orb_decision_attribution TO alt_paper_reader",
            "GRANT SELECT ON public.orb_controls TO alt_paper_executor",
            "GRANT SELECT, UPDATE ON public.orb_controls TO alt_paper_control",
            "GRANT SELECT, INSERT ON public.orb_control_events TO alt_paper_control",
            "GRANT SELECT ON public.orb_positions TO alt_paper_control",
            "GRANT SELECT ON public.orb_control_events TO alt_paper_executor",
            "GRANT SELECT, INSERT, UPDATE ON public.alloc_rebalances, public.alloc_orders, "
            "public.alloc_ledger, public.alloc_dividends TO alt_paper_executor",
        ]
        for grant in grants:
            await conn.execute(text(grant))

    log.info("DB roles and grants applied")


async def main() -> None:
    # 1. Run alembic migrations — pass DATABASE_URL explicitly so alembic
    #    can connect as the postgres superuser, not the app role.
    # Try registered secret name first, then short file name
    db_admin = _read_secret(
        "alpharadar-basic-observe-postgres-password",  # registered secret
        "db_admin",                                     # file-based fallback
    )
    db_host = os.environ.get("POSTGRES_HOST", "db")
    db_name = os.environ.get("POSTGRES_DB", "observer")
    db_url = f"postgresql+asyncpg://postgres:{db_admin}@{db_host}/{db_name}"

    log.info("Running alembic upgrade head …")
    env = {**os.environ, "DATABASE_URL": db_url}
    result = subprocess.run(
        ["alembic", "upgrade", "head"],
        capture_output=False,
        env=env,
    )
    if result.returncode != 0:
        raise SystemExit(f"MIGRATION_FAILED exit_code={result.returncode}")
    log.info("Migrations complete")

    # 2. Read credentials (db_admin already read above for alembic URL)
    executor_pass = _read_secret("alt-paper-executor-db", "executor_db")
    reader_pass   = _read_secret("alt-paper-reader-db",   "read_db")
    url = db_url  # reuse the same URL built above

    engine = create_async_engine(url, pool_size=1, pool_pre_ping=True)
    try:
        # 3. Verify migration version
        async with engine.connect() as conn:
            ver = (await conn.execute(
                text("SELECT version_num FROM alembic_version")
            )).scalar_one()
        log.info("Schema version: %s", ver)
        if ver != "0083_alloc_tables":
            raise SystemExit(
                f"UNEXPECTED_SCHEMA expected=0083_alloc_tables got={ver}"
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
