"""E08/BT4: restore a consistent logical backup into an isolated disposable Postgres.

Only the local read-only observer is supported. Source transactions are read-only.
The private backup contains account data; only counts/digests go in the receipt.
"""

import hashlib
import json
import os
import re
import subprocess as sp
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from tempfile import NamedTemporaryFile
from uuid import uuid4

from pathlib import Path

NAME = "alpharadar-basic-observe"
ROOT = Path.home()/".local/share/alpharadar/alpaca-paper/basic-observer"

SOURCE = NAME + "-db"


def command(container, *args):
    return ["podman", "exec", "-i", container, *args]


def psql(container):
    return command(
        container, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "observer", "-d", "observer"
    )


@contextmanager
def snapshot():
    with sp.Popen(psql(SOURCE), stdin=sp.PIPE, stdout=sp.PIPE, text=True) as p:
        try:
            p.stdin.write(
                "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\nSELECT pg_export_snapshot();\n"
            )
            p.stdin.flush()
            snap = p.stdout.readline().strip()
            if not re.fullmatch("[A-Fa-f0-9-]+", snap):
                raise RuntimeError("Snapshot unavailable")
            yield snap
        finally:
            if p.poll() is None:
                p.stdin.write("ROLLBACK;\n\\q\n")
                p.stdin.close()
                p.wait(timeout=15)


def manifest(container, snap=None):
    pre = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
    if snap:
        pre += f"SET TRANSACTION SNAPSHOT '{snap}';\n"
    listing = (
        sp.check_output(
            psql(container),
            input=(
                pre + "SELECT tablename FROM pg_tables "
                "WHERE schemaname='public' ORDER BY tablename;\nCOMMIT;\n"
            ).encode(),
        )
        .decode()
        .splitlines()
    )
    result = {}
    for name in listing:
        if not re.fullmatch("[a-z0-9_]+", name):
            raise RuntimeError("Unexpected table name")
        # Hash in PostgreSQL; raw financial rows never cross the container boundary.
        sql = (
            pre + "SET LOCAL timezone='UTC';\nSELECT count(*),encode(sha256(convert_to("
            "coalesce(string_agg(h,'' ORDER BY h COLLATE \"C\"),''),'UTF8')),'hex') FROM "
            f"(SELECT encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') AS h "
            f'FROM public."{name}" t) AS hashed;\nCOMMIT;\n'
        )
        n, h = sp.check_output(psql(container), input=sql.encode()).decode().strip().split("|")
        result[name] = [int(n), h]
    return result


def main():
    started = time.monotonic()
    backup = ROOT / "backups"
    backup.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = NAME + "-restore-" + uuid4().hex[:12]
    created = False
    with snapshot() as snap, NamedTemporaryFile(dir=backup, suffix=".dump") as archive:
        with open(archive.name, "wb") as out:
            sp.run(
                command(
                    SOURCE, "pg_dump", "-U", "observer", "-d", "observer", "-Fc", "--snapshot", snap
                ),
                stdout=out,
                check=True,
            )
            out.flush()
            os.fsync(out.fileno())
        before = manifest(SOURCE, snap)
        with open(archive.name, "rb") as f:
            fingerprint = hashlib.file_digest(f, "sha256").hexdigest()
        try:
            sp.run(
                [
                    "podman",
                    "run",
                    "-d",
                    "--name",
                    temp,
                    "--network",
                    "none",
                    "--tmpfs",
                    "/var/lib/postgresql/data",
                    "-e",
                    "POSTGRES_USER=observer",
                    "-e",
                    "POSTGRES_DB=observer",
                    "-e",
                    "POSTGRES_HOST_AUTH_METHOD=trust",
                    "--health-cmd",
                    "pg_isready -U observer -d observer",
                    "--health-interval",
                    "1s",
                    "--health-retries",
                    "30",
                    "docker.io/library/postgres:16-alpine",
                ],
                check=True,
                stdout=sp.DEVNULL,
            )
            created = True
            sp.run(
                ["podman", "wait", "--condition", "healthy", temp],
                check=True,
                stdout=sp.DEVNULL,
                timeout=60,
            )
            with open(archive.name, "rb") as f:
                sp.run(
                    command(
                        temp,
                        "pg_restore",
                        "--exit-on-error",
                        "--single-transaction",
                        "-U",
                        "observer",
                        "-d",
                        "observer",
                    ),
                    stdin=f,
                    check=True,
                )
            after = manifest(temp)
            if before != after:
                raise RuntimeError("Restored table counts or digests differ")
            path = backup / (fingerprint + ".dump")
            if not path.exists():
                os.link(archive.name, path)
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != fingerprint:
                    raise RuntimeError("Backup conflict")
        finally:
            if created:
                sp.run(["podman", "rm", "-fv", temp], stdout=sp.DEVNULL, check=True)
    report = dict(
        kind="LOCAL_LOGICAL_RESTORE",
        observedAt=datetime.now(UTC).isoformat(),
        result="PASS",
        backupSha256=fingerprint,
        publicTables=len(before),
        rows=sum(v[0] for v in before.values()),
        manifestSha256=hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest(),
        durationSeconds=round(time.monotonic() - started, 1),
        externalNetwork=False,
    )
    raw = json.dumps(report, sort_keys=True, indent=2).encode()
    receipt = ROOT / "receipts" / ("restore-" + hashlib.sha256(raw).hexdigest() + ".json")
    with receipt.open("xb") as f:
        f.write(raw)
    receipt.chmod(0o600)
    print(report, receipt)


if __name__ == "__main__":
    main()
