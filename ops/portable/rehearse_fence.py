"""Run only inside a disconnected PostgreSQL fixture, never on the operating DB."""

import asyncio
import secrets
from pathlib import Path

import asyncpg


async def main():
    assert not any(
        row.split()[1] == "00000000" for row in Path("/proc/net/route").read_text().splitlines()[1:]
    )
    admin = await asyncpg.connect(
        host="/var/run/postgresql", user="postgres", database="fence_test"
    )
    assert await admin.fetchval("select current_database()") == "fence_test"
    assert not await admin.fetchval(
        "select exists(select from pg_roles where rolname='alt_paper_executor')"
    )
    old, new, reverse = [secrets.token_hex(32) for _ in range(3)]
    await admin.execute(f"create role alt_paper_executor login noinherit password '{old}'")

    async def connect(pw):
        return await asyncpg.connect(
            host="127.0.0.1", database="fence_test", user="alt_paper_executor", password=pw
        )

    async def denied(pw):
        try:
            c = await connect(pw)
        except (asyncpg.InvalidAuthorizationSpecificationError, asyncpg.InvalidPasswordError):
            return
        await c.close()
        raise AssertionError("RETIRED_CREDENTIAL_STILL_WORKS")

    lock = "select pg_try_advisory_lock(hashtextextended('ranked-pilot:fixture',0))"

    async def handoff(incumbent, retired, fresh):
        await admin.execute("alter role alt_paper_executor nologin")
        await denied(retired)
        assert await incumbent.fetchval("select 1") == 1  # NOLOGIN alone is insufficient
        await admin.execute("""select pg_terminate_backend(pid) from pg_stat_activity
                               where usename='alt_paper_executor' and datname=current_database()""")
        for _ in range(30):
            if (
                await admin.fetchval(
                    "select count(*) from pg_stat_activity where usename='alt_paper_executor'"
                )
                == 0
            ):
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("SOURCE_SESSIONS_REMAIN")
        await admin.execute(f"alter role alt_paper_executor password '{fresh}' login")
        await denied(retired)
        c = await connect(fresh)
        assert await c.fetchval(lock)
        competitor = await connect(fresh)
        assert not await competitor.fetchval(lock)
        await competitor.close()
        return c

    incumbent = await connect(old)
    assert await incumbent.fetchval(lock)
    replacement = await handoff(incumbent, old, new)
    rollback = await handoff(replacement, new, reverse)
    await denied(old)
    await rollback.close()
    await admin.close()
    print("PASS: source session drained, retired credential denied, one lease, reverse fence")


if __name__ == "__main__":
    asyncio.run(main())
