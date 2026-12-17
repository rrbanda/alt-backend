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
    # Each entry is (env_var, [candidate_secret_filenames...]).
    # Tries each filename in order; first found wins.
    # Short names are for file-based SECRET_DIR deployments.
    # Long names (alpharadar-basic-observe-*) are for registered-secret deployments.
    for key, candidates in (
        ("POSTGRES_PASSWORD", ["db_login", "db_admin",
                               "alpharadar-basic-observe-postgres-password"]),
        ("ALPACA_KEY_ID",     ["broker_key",
                               "alpharadar-basic-observe-alpaca-key-id"]),
        ("ALPACA_SECRET_KEY", ["broker_secret",
                               "alpharadar-basic-observe-alpaca-secret-key"]),
        ("ALPACA_EXPECTED_ACCOUNT_NUMBER", ["broker_number",
                               "alpharadar-basic-observe-alpaca-expected-account-number"]),
    ):
        # Security check: broker creds must only be in allowed roles
        is_alpaca = key.startswith("ALPACA_")
        already_set = bool(os.getenv(key))
        any_file = any((Path("/run/secrets") / f).is_file() for f in candidates)
        if (
            is_alpaca
            and role not in ("broker-boundary", "executor", "startup-grant", "orb-worker", "api")
            and (any_file or already_set)
        ):
            raise ValueError("BROKER_SECRET_OUTSIDE_BOUNDARY")
        # Find the first available secret file
        if not already_set:
            for fname in candidates:
                p = Path("/run/secrets") / fname
                if p.is_file():
                    v = p.read_text().strip()
                    if not v:
                        raise ValueError(f"EMPTY_SECRET: {fname}")
                    os.environ[key] = v
                    break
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


async def issue_startup_grant():
    """Pre-configured grant and approval gate — no human clicks required.

    Two independent actions, run in order:

    1. APPROVAL FILE — write /approval/enabled from GRANT_TRADING_ENABLED env var.
       GRANT_TRADING_ENABLED=true  → writes "APPROVED" (trading enabled on first tick)
       GRANT_TRADING_ENABLED=false → removes the file (trading blocked on first tick)
       The file can be overwritten at runtime for hot-reload without restarting any container.
       The executor mounts the approval volume read-only; only this role writes to it.

    2. GRANT ISSUANCE — issue a non-expiring OWNER_CLI_UNTIL_DISABLED grant if none exists.
       Idempotent: exits cleanly if an active grant already exists.
       Requires: GRANT_AUTO_ISSUE=true, DESK_ASSERTION_SECRET, PAPER_CLI_UNTIL_DISABLED=true,
       PAPER_CLI_OWNER_VERIFIER (non-empty), and broker secrets for the account snapshot.

    Runs once at stack start (restart: no). A non-zero exit keeps the executor from starting.
    """
    from app.auth import User
    from app.config import settings as s
    from app.database import async_session_factory as sessions
    from app.research.decisions import digest
    from app.services import standing_grant as grant_svc
    from app.services.validation_book import account_sample
    from jose import jwt as jose_jwt
    from sqlalchemy import text

    # ── 1. Write trading approval state to DB — always, even if grant already exists ─────────
    scope = s.gate_scope
    trading_enabled = os.getenv("GRANT_TRADING_ENABLED", "").lower() == "true"
    async with sessions.begin() as db:
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from app.models.gate import TradingApproval

        await db.execute(
            pg_insert(TradingApproval)
            .values(scope=scope, approved=trading_enabled, updated_at=datetime.now(UTC), updated_by="startup-grant")
            .on_conflict_do_update(
                index_elements=["scope"],
                set_={"approved": trading_enabled, "updated_at": datetime.now(UTC), "updated_by": "startup-grant"},
            )
        )
    print(f"TRADING_{'ENABLED' if trading_enabled else 'DISABLED'} written to DB", flush=True)

    # ── 2. Grant issuance ────────────────────────────────────────────────────────────────────
    if os.getenv("GRANT_AUTO_ISSUE", "").lower() != "true":
        print("GRANT_AUTO_ISSUE not set — skipping grant issuance", flush=True)
        return

    if not s.PAPER_CLI_UNTIL_DISABLED or not s.PAPER_CLI_OWNER_VERIFIER:
        raise ValueError(
            "PAPER_CLI_UNTIL_DISABLED=true and PAPER_CLI_OWNER_VERIFIER must be set "
            "when GRANT_AUTO_ISSUE=true"
        )

    native = s.MOMENTUM_VALIDATION_ACCOUNT_ID

    async with sessions() as db:
        sleeve_row = (
            await db.execute(
                text("select desk from standing_sleeves where scope=:s and native=:n"),
                dict(s=scope, n=native),
            )
        ).one_or_none()
        if not sleeve_row:
            raise ValueError(
                "STANDING_SLEEVE_NOT_PROVISIONED — provision the sleeve before startup-grant"
            )
        desk = sleeve_row[0]

        # MANDATE_REF-aware idempotent check.
        # When the portable fence receipt references a specific grant, we must
        # not silently issue a new one that would cause a MANDATE_REF mismatch.
        mandate_ref = os.environ.get("MANDATE_REF", "")
        if mandate_ref:
            active_pinned = await db.scalar(
                text("""select id from standing_grants
                        where id=:r and native=:n and disabled_at is null"""),
                {"r": mandate_ref, "n": native},
            )
            if active_pinned:
                print(f"STARTUP_GRANT_MANDATE_REF_ACTIVE id={mandate_ref[:16]}…", flush=True)
                return
            revoked_pinned = await db.scalar(
                text("select id from standing_grants where id=:r and native=:n"),
                {"r": mandate_ref, "n": native},
            )
            if revoked_pinned:
                raise ValueError(
                    f"MANDATE_REF_GRANT_DISABLED id={mandate_ref[:16]}… — "
                    "the portable fence receipt references this grant; "
                    "update fence.receipt before reissuing a new grant"
                )
            # Grant in MANDATE_REF doesn't exist yet — first startup, fall through to issuance.
        else:
            existing = await db.scalar(
                text("""select id from standing_grants
                        where native=:n and disabled_at is null
                          and (expires is null or expires > now())
                        limit 1"""),
                {"n": native},
            )
            if existing:
                print(f"STARTUP_GRANT_ALREADY_ACTIVE id={existing[:16]}…", flush=True)
                return

    secret = s.DESK_ASSERTION_SECRET
    if not secret:
        raise ValueError("DESK_ASSERTION_SECRET_REQUIRED_FOR_GRANT_AUTO_ISSUE")

    now = datetime.now(UTC)
    now_ts = int(now.timestamp())
    jose_jwt.encode(
        {
            "sub": s.OWNER_SUBJECT,
            "scope": scope,
            "mode": s.TRADING_MODE.value,
            "iss": s.DESK_ISSUER,
            "aud": s.DESK_AUDIENCE,
            "iat": now_ts,
            "exp": now_ts + 240,
        },
        secret,
        algorithm="HS256",
    )  # validates secret is usable before the DB write

    snap = await account_sample(native)
    user = User(id=s.OWNER_SUBJECT, email=None, scope=scope)

    if s.GRANT_FREE_PAPER:
        # Activate an already-reviewed and consented pilot grant by reference.
        # The policy must have been generated through the review path
        # (POST /standing/grants/review then POST /standing/grants/consent with
        # issuer=alt_paper_control) BEFORE the first startup. startup-grant never
        # constructs a policy at runtime — require_pending() would reject it because
        # the issued timestamp in a freshly built policy cannot match the stored consent.
        # The DB session runs as alt_paper_control (from /run/secrets/control_db).
        control_pass_path = Path("/run/secrets/control_db")
        if not control_pass_path.is_file():
            raise ValueError("CONTROL_DB_SECRET_REQUIRED_FOR_GRANT_FREE_PAPER")
        control_pass = control_pass_path.read_text().strip()
        if not control_pass:
            raise ValueError("CONTROL_DB_SECRET_EMPTY")

        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
        from sqlalchemy.engine import URL as SAURL
        from sqlalchemy.ext.asyncio import async_sessionmaker as _asm
        from app.services import pilot_pending

        control_url = SAURL.create(
            "postgresql+asyncpg",
            username="alt_paper_control",
            password=control_pass,
            host=os.environ.get("POSTGRES_HOST", "db"),
            port=int(os.environ.get("POSTGRES_PORT", "5432")),
            database=os.environ.get("POSTGRES_DB", "observer"),
        )
        control_engine = create_async_engine(control_url, pool_pre_ping=True, pool_size=1)
        try:
            control_sessions = _asm(control_engine, expire_on_commit=False, class_=AsyncSession)
            # Find the most recent unrevoked local pilot consent for this image.
            async with control_sessions() as db:
                pending_ref = await db.scalar(
                    text("""select c.ref from pilot_pending_consents c
                        where c.native=:n and c.scope=:s and c.issuer='alt_paper_control'
                        and c.body->>'releaseImage'=:img
                        and not exists(
                            select 1 from pilot_pending_revocations v where v.ref=c.ref)
                        order by c.accepted desc limit 1"""),
                    dict(n=native, s=scope, img=s.PAPER_EXECUTOR_IMAGE),
                )
            if not pending_ref:
                raise ValueError(
                    "PENDING_CONSENT_REQUIRED — record Approval B through the grant review "
                    "path before starting with GRANT_FREE_PAPER=true: "
                    "POST /api/v1/standing/grants/review, then "
                    "POST /api/v1/standing/grants/consent"
                )
            result = await pilot_pending.activate(pending_ref, sessions=control_sessions)
            print(f"STARTUP_GRANT_ACTIVATED (free_paper) ref={pending_ref[:16]}… result={result}", flush=True)
        finally:
            await control_engine.dispose()
    else:
        # OWNER_CLI_UNTIL_DISABLED path: standard underwriting, no cost-statement bypass.
        # Requires PAPER_CLI_UNTIL_DISABLED=true and PAPER_CLI_OWNER_VERIFIER to be set.
        body = grant_svc.policy(scope, desk, native, now, swing=True, market=False, until_disabled=True)
        ref = digest(body)
        async with sessions.begin() as db:
            await grant_svc.enable(db, user, body, ref, snap=snap, now=now, owner_cli=True)
        print(f"STARTUP_GRANT_ISSUED (owner_cli) id={ref[:16]}…", flush=True)


if __name__ == "__main__":
    role = sys.argv[1]
    sys.path.insert(0, "/app")
    sys.path.insert(0, "/ops")
    configure(role)
    if role == "startup-grant":
        asyncio.run(issue_startup_grant())
    elif role == "api":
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
    elif role == "orb-worker":
        # run() installs the SIGTERM handler: a bare asyncio.run() let SIGTERM kill the
        # worker mid-session with no task cancellation or connection cleanup.
        from app.orb_worker import run as orb_run

        orb_run()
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
