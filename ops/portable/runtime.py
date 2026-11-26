"""AR-004/BT1/BT3 container entrypoint. No engine socket or host-session APIs."""

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, time
from pathlib import Path


def configure(role):
    if os.getenv("ENVIRONMENT") != "paper" or os.getenv("TRADING_MODE") != "PAPER":
        raise ValueError("PAPER_ONLY")
    # Compose file secrets, not CLI or container-inspect credential values.
    for key, file in (
        ("POSTGRES_PASSWORD", "db_login"),
        ("ALPACA_KEY_ID", "broker_key"),
        ("ALPACA_SECRET_KEY", "broker_secret"),
        ("ALPACA_EXPECTED_ACCOUNT_NUMBER", "broker_number"),
    ):
        p = Path("/run/secrets") / file
        if (
            key.startswith("ALPACA_")
            and role not in ("broker-boundary", "executor")
            and (p.exists() or os.getenv(key))
        ):
            raise ValueError("BROKER_SECRET_OUTSIDE_BOUNDARY")
        if p.is_file():
            v = p.read_text().strip()
            if not v:
                raise ValueError("EMPTY_SECRET")
            os.environ[key] = v
    if role == "observer":
        # asyncpg Unix socket. The #36 append function rejects TCP.
        from sqlalchemy.engine import URL

        os.environ["DATABASE_URL"] = URL.create(
            "postgresql+asyncpg",
            username="alt_paper_minute_observer",
            password=os.environ["POSTGRES_PASSWORD"],
            database=os.environ["POSTGRES_DB"],
            query={"host": "/var/run/postgresql"},
        ).render_as_string(hide_password=False)


async def scan_once(now):
    from app.config import settings as s
    from app.database import async_session_factory as sessions
    from app.services.activations import process_one, slot
    from app.services.session_scan import MOMENTUM
    from app.services.ranked_opening import archive
    from sqlalchemy import text

    day, _ = slot(now, MOMENTUM)
    path = Path(s.ALT_MOM_SCAN_ARCHIVE) / (str(day) + ".json")
    if not path.exists():
        return "AWAITING_DATED_ARCHIVE"
    async with sessions() as db:
        completed = await db.scalar(
            text("""select exists(select from strategy_activations a
          join activation_runs r on r.activation_id=a.id and r.revision=a.revision
          join desk_scans b on b.id=r.scan_id and b.session=r.session and b.scope=a.scope
          where a.active and a.scope=:s and a.version=:v and a.mode='PAPER' and r.session=:d
          and b.result->>'status'='COMPLETE')"""),
            {"s": s.gate_scope, "v": MOMENTUM, "d": day},
        )
    if completed:
        return "SCAN_PUBLISHED"
    archive(day, complete=False)  # validates provider/date; never authorizes an entry
    async with sessions.begin() as db:
        await process_one(db, now, only_version=MOMENTUM)
    return "SCHEDULER_CHECKED"


async def observe(now):
    from app.config import settings as s
    from app.database import async_session_factory as sessions
    from app.research import alt_mom as m
    from app.research.decisions import digest
    from app.services.standing_sleeve import raw_id, minute
    from read_boundary import request
    from sqlalchemy import text

    day = now.astimezone(m.ET).date()
    close = m.schedule(day, day).get(day)
    if not close or not datetime.combine(day, time(9, 30), m.ET) <= now < close:
        return "MARKET_CLOSED"
    async with sessions() as db:
        scope, desk, n, ref, base = (
            await db.execute(text("select scope,desk,native,ref,baseline from risk_capture.bound"))
        ).one()
    if (
        scope != s.gate_scope
        or n != s.MOMENTUM_VALIDATION_ACCOUNT_ID
        or ref != os.environ["RISK_EPOCH_REF"]
        or ref != digest(base)
    ):
        raise ValueError("OBSERVER_BINDING_CHANGED")
    projection = await request("observer", {"op": "minute"})
    start = datetime.fromisoformat(projection["start"])
    at = datetime.fromisoformat(projection["at"])
    if (
        projection["native"] != n
        or not now <= start <= at < close
        or minute(start) != minute(at)
        or minute(now) != minute(at)
        or at < datetime.fromisoformat(base["at"])
        or not 0 <= (datetime.now(UTC) - start).total_seconds() <= 5
    ):
        raise ValueError("STALE_OBSERVER_BOOK")
    sample = {k: projection[k] for k in ("at", "native", "holdings", "bookRef", "activityRef")}
    sample["baselineRef"] = ref
    async with sessions.begin() as db:
        result = await db.scalar(
            text("select risk_capture.append_minute(:id,:start,cast(:b as jsonb))"),
            dict(
                id=raw_id(scope, desk, n, base, at),
                start=start,
                b=json.dumps(sample),
            ),
        )
    if result not in ("INSERTED", "ALREADY_RECORDED"):
        raise ValueError("APPEND_UNCONFIRMED")
    return result


async def tick_loop(action):
    while True:
        try:
            status = await action(datetime.now(UTC))
            Path("/tmp/runtime-health").write_text(status)
        except Exception as exc:
            Path("/tmp/runtime-health").unlink(missing_ok=True)
            print("CHECK_FAILED", type(exc).__name__, flush=True)
        await asyncio.sleep(10)


async def check_identity():
    from app.config import settings as s
    from app.database import async_session_factory as sessions
    from app.services.standing_swing import authority
    from app.services.standing_worker_identity import verify
    from sqlalchemy import text

    async with sessions() as db:
        await db.execute(text("set transaction read only"))
        await verify(db)
        d, n, ref = (
            await db.execute(
                text("select desk,native,ref from pilot_risk_epochs where scope=:s"),
                {"s": s.gate_scope},
            )
        ).one()
        if n != s.MOMENTUM_VALIDATION_ACCOUNT_ID or ref != os.environ["RISK_EPOCH_REF"]:
            raise ValueError("ACCOUNT_OR_EPOCH_CHANGED")
        g, _ = await authority(db, d, n, datetime.now(UTC))
        if (
            g["id"] != os.environ["MANDATE_REF"]
            or g["policy"]["releaseImage"] != s.PAPER_EXECUTOR_IMAGE
        ):
            raise ValueError("AUTHORITY_CHANGED")
        return "EXISTING_AUTHORITY_VERIFIED"


if __name__ == "__main__":
    role = sys.argv[1]
    sys.path.insert(0, "/app")
    sys.path.insert(0, "/ops")
    configure(role)
    if role == "api":
        os.execv(sys.executable, [sys.executable, "-B", "-m", "app"])
    elif role == "capture":
        from read_boundary import market_read, public_fetch
        from scripts.capture_momentum_session import daily

        asyncio.run(
            daily(
                Path(os.environ["ALT_MOM_SCAN_ARCHIVE"]),
                broker_read=market_read,
                public_fetch=public_fetch,
            )
        )
    elif role == "broker-boundary":
        from read_boundary import serve

        asyncio.run(serve(os.environ["MOMENTUM_VALIDATION_ACCOUNT_ID"]))
    elif role in ("scanner", "observer"):
        asyncio.run(tick_loop(scan_once if role == "scanner" else observe))
    elif role == "doctor":
        print(asyncio.run(check_identity()))
    elif role == "supervisor":

        async def check(_):
            return await check_identity()

        asyncio.run(tick_loop(check))
    elif role == "wake-supervisor":
        from wake import supervise

        asyncio.run(supervise())
    elif role == "executor":
        from read_boundary import serve
        from wake import run_worker

        async def maintain_worker():
            while True:
                try:
                    await run_worker()
                except Exception as exc:
                    # Keep the read projections available while the writer is
                    # fenced. No claim or wire command is retried here.
                    print("WRITER_BLOCKED", type(exc).__name__, flush=True)
                await asyncio.sleep(5)

        async def run_boundary():
            async with asyncio.TaskGroup() as group:
                group.create_task(serve(os.environ["MOMENTUM_VALIDATION_ACCOUNT_ID"]))
                group.create_task(maintain_worker())

        asyncio.run(run_boundary())
    else:
        raise SystemExit("UNKNOWN_SERVICE_ROLE")
