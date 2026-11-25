"""Install on an already frozen 0045 Paper desk. Never start the executor."""

import argparse
import base64
import hashlib
import hmac
import os
import secrets
import subprocess
from pathlib import Path

from scripts.local_standing_control import DB, NETWORK, ROOT, args_for, binding, capture


def psql(sql):
    r = subprocess.run(
        [
            "podman",
            "exec",
            "-i",
            DB,
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "observer",
            "-d",
            "observer",
        ],
        input=sql.encode(),
        capture_output=True,
    )
    if r.returncode:
        # Do not log submitted credential-verifier DDL.
        raise RuntimeError("Paper database administration failed")
    return r.stdout.decode().strip()


def scram(password):
    salt = secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 4096)
    client = hmac.digest(salted, b"Client Key", "sha256")

    def b64(x):
        return base64.b64encode(x).decode()

    return (
        "SCRAM-SHA-256$4096:"
        + b64(salt)
        + "$"
        + b64(hashlib.sha256(client).digest())
        + ":"
        + b64(hmac.digest(salted, b"Server Key", "sha256"))
    )


def install(ev):
    image = (ev / "image").read_text().strip()
    release = (ev / "release-sha").read_text().strip()
    label = capture(
        "image",
        "inspect",
        image,
        "--format",
        '{{ index .Labels "org.opencontainers.image.revision" }}',
    )
    if (
        label != release
        or not (ev / "pre.dump").stat().st_size
        or not (ev / "roles-rehearsal.log").is_file()
    ):
        raise ValueError("VERIFIED_RELEASE_AND_RESTORE_REQUIRED")
    for name in ("full", "provider"):
        result = (ev / (name + ".log")).read_text().splitlines()[-1]
        if " passed" not in result or any(x in result for x in (" failed", " error", "xfailed")):
            raise ValueError("ACCEPTANCE_PENDING")
    if (
        ROOT.exists()
        or capture("inspect", "alpharadar-standing-paper-worker", "--format", "{{.State.Running}}")
        != "false"
    ):
        raise ValueError("FRESH_DISABLED_PROFILE_REQUIRED")
    if (
        capture("inspect", "alpharadar-standing-paper-worker", "--format", "{{.Image}}")
        != "aac176ea36adca450fa8672ee0b63df0d9bd68b7c84733def0c90d541b08fc7d"
    ):
        raise ValueError("REVIEW_PREVIOUS_EXECUTOR")
    check = """select concat_ws('|',gate_status,updated_at='2026-11-21 03:03:05.821536+00',
        (select generation from paper_validation_epochs where scope='paper:local-strategy-shadow'),
        (select count(*) from standing_grants),(select count(*) from standing_sleeves),
        (select count(*) from paper_validation_tickets),(select count(*) from momentum_run_positions),
        (select count(*) from momentum_writes),(select count(*) from paper_auto_once))
        from trading_gates where id=1 and environment='paper' and installation_id='local-strategy-shadow'"""
    if (
        psql(check) != "FROZEN|t|0|0|0|0|0|0|0"
        or psql("select version_num from alembic_version") != "0045"
    ):
        raise ValueError("FROZEN_IDLE_0045_REQUIRED")
    _, native = binding()
    roles = ("reader", "control", "executor")
    if (
        psql(
            "select count(*) from pg_roles where rolname in ('alt_paper_reader','alt_paper_control','alt_paper_executor')"
        )
        != "0"
    ):
        raise ValueError("EXISTING_ROLES_REQUIRE_REVIEW")
    for role in roles:
        if (
            subprocess.run(["podman", "secret", "exists", "alt-paper-" + role + "-db"]).returncode
            == 0
        ):
            raise ValueError("EXISTING_CREDENTIAL_REQUIRES_REVIEW")
    subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "--network",
            NETWORK,
            "-e",
            "POSTGRES_HOST=" + DB,
            "-e",
            "POSTGRES_DB=observer",
            "-e",
            "POSTGRES_USER=observer",
            "--secret",
            NETWORK + "-postgres-password,type=env,target=POSTGRES_PASSWORD",
            image,
            "alembic",
            "upgrade",
            "0052_entry_diagnostics",
        ],
        check=True,
    )
    sql = ["BEGIN"]
    for role in roles:
        pw = secrets.token_urlsafe(48)
        subprocess.run(
            ["podman", "secret", "create", "alt-paper-" + role + "-db", "-"],
            input=pw.encode(),
            check=True,
            stdout=subprocess.DEVNULL,
        )
        sql.append(
            f"CREATE ROLE alt_paper_{role} LOGIN NOINHERIT NOSUPERUSER NOCREATEROLE "
            f"NOCREATEDB NOREPLICATION NOBYPASSRLS PASSWORD '{scram(pw)}'"
        )
    for filename in ("standing_control_acl.sql", "standing_executor_acl.sql"):
        sql.append((ev / "src" / "scripts" / filename).read_text())
    psql(";\n".join(sql + ["COMMIT;"]))
    os.umask(0o077)
    ROOT.mkdir(mode=0o700)
    for d in ("owner", "review", "readers"):
        (ROOT / d).mkdir(mode=0o700)
    (ROOT / "image").write_text(image + "\n")
    from app.services.incident_journal import provision

    spool = ROOT / "executor-incidents"
    spool.mkdir(mode=0o700)
    provision(spool, native)
    # Do not start the worker to test credentials or privilege separation.
    code = (
        "import asyncio\nfrom app.database import async_session_factory as f\n"
        "from app.services.standing_worker_identity import verify\n"
        "async def check():\n async with f() as db: await verify(db)\nasyncio.run(check())"
    )
    subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            *args_for("executor", native, image),
            image,
            "python",
            "-c",
            code,
        ],
        check=True,
    )
    capture(
        "create",
        "--name",
        "alt-paper-0046-executor",
        "--restart",
        "unless-stopped",
        *args_for("executor", native, image),
        image,
        "python",
        "-m",
        "app.validation_worker",
    )
    capture(
        "run",
        "-d",
        "--name",
        "alt-paper-0046-reader",
        "--restart",
        "unless-stopped",
        "-p",
        "127.0.0.1:18851:8000",
        *args_for("reader", native, image),
        image,
        "python",
        "-m",
        "uvicorn",
        "app.standing_read_api:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--no-access-log",
    )
    if (
        psql(check) != "FROZEN|t|0|0|0|0|0|0|0"
        or capture("inspect", "alt-paper-0046-executor", "--format", "{{.State.Running}}")
        != "false"
    ):
        raise RuntimeError("POST_DEPLOYMENT_CHECK_FAILED")
    # Only the stopped predecessor, never a running executor. Its old image
    # remains available for forensic inspection without its superuser mount.
    capture("rm", "alpharadar-standing-paper-worker")
    capture("rename", "alt-paper-0046-executor", "alpharadar-standing-paper-worker")
    print("Read API installed on loopback:18851. Executor created and stopped. No owner enrolled.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    install(parser.parse_args().evidence)
