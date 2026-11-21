"""Local Paper executor interlock. Only the installer may create this store."""

import hashlib
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from app.config import settings

_failed = False


def provision(directory, native):
    path = Path(directory) / "stops.sqlite"
    # Exclusive creation. Reinstall/rollback must reuse, never initialize over it.
    with path.open("xb"):
        pass
    path.chmod(0o600)
    cx = sqlite3.connect(path)
    try:
        with cx:
            cx.execute("create table binding(native text primary key)")
            cx.execute("insert into binding values(?)", (native,))
            cx.execute("""create table incidents(id text primary key,desk text not null,
                position text not null,reason text not null)""")
    finally:
        cx.close()
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


@contextmanager
def transaction(*, exclusive=False):
    if not settings.PAPER_INCIDENT_DIR or not settings.MOMENTUM_VALIDATION_ACCOUNT_ID:
        raise RuntimeError("PAPER_INCIDENT_STORE_REQUIRED")
    path = (Path(settings.PAPER_INCIDENT_DIR) / "stops.sqlite").resolve()
    cx = sqlite3.connect(
        path.as_uri() + "?mode=rw",
        uri=True,
        timeout=0 if not exclusive else 12,
        isolation_level=None,
    )
    try:
        cx.execute("pragma synchronous=FULL")
        cx.execute("begin exclusive" if exclusive else "begin")
        if cx.execute("select native from binding").fetchall() != [
            (settings.MOMENTUM_VALIDATION_ACCOUNT_ID,)
        ]:
            raise RuntimeError("INCIDENT_ACCOUNT_MISMATCH")
        yield cx
        cx.commit()
    finally:
        cx.close()


@contextmanager
def handoff():
    # Shared file lock through the actual bounded broker request. A stop waits
    # for an already-in-flight request, never for a second submission.
    if _failed:
        raise RuntimeError("INCIDENT_STORE_UNHEALTHY")
    with transaction() as cx:
        if cx.execute("select 1 from incidents limit 1").fetchone():
            raise RuntimeError("EXECUTOR_INCIDENT_LATCHED")
        yield


def record(scope, desk, position, reason):
    global _failed
    if scope != "paper:local-strategy-shadow" or not reason.startswith("MOM_"):
        raise ValueError("INVALID_EXECUTOR_INCIDENT")
    key = hashlib.sha256((scope + ":" + position + ":" + reason).encode()).hexdigest()
    try:
        with transaction(exclusive=True) as cx:
            cx.execute(
                "insert or ignore into incidents values(?,?,?,?)", (key, desk, position, reason)
            )
    except Exception:
        _failed = True
        raise
    return key


def records():
    with transaction() as cx:
        return cx.execute("select id,desk,position,reason from incidents order by id").fetchall()
