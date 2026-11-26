"""Private wake-only socket. A pulse carries neither work nor authority."""

import asyncio
import contextlib
import fcntl
import os
import socket
from pathlib import Path

PATH = Path("/wake/worker.sock")
WAKE = b"WAKE\n"


@contextlib.contextmanager
def receiver(path=PATH):
    with (
        path.with_suffix(".lock").open("a") as lock,
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.is_socket():
            path.unlink()
        sock.bind(str(path))
        try:
            os.chmod(path, 0o600)
            sock.setblocking(False)
            yield sock
        finally:
            path.unlink(missing_ok=True)


async def wait(sock):
    # One extra byte distinguishes overlong datagrams from the exact literal.
    while await asyncio.get_running_loop().sock_recv(sock, len(WAKE) + 1) != WAKE:
        pass


def pulse(path=PATH):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        sock.sendto(WAKE, str(path))


async def supervise():
    while True:
        try:
            pulse()
        except (FileNotFoundError, ConnectionRefusedError, BlockingIOError):
            pass
        Path("/tmp/runtime-health").write_text("WAKE_LOOP_ONLY")
        await asyncio.sleep(2)


async def run_worker():
    from datetime import UTC, datetime

    from sqlalchemy import text

    from app import momentum_worker
    from app.config import settings
    from app.database import async_session_factory
    from app.services import auto_ranked_pilot as pilot
    from app.services import pilot_risk_epoch
    from app.services.validation_book import account_sample
    from ops.portable.dispatch_fence import require, validate
    from scripts.ranked_pilot_worker import main

    with receiver() as sock:
        pid = None

        async def guard(db, entry):
            require(pid is not None)
            return await validate(db, pid, entry=entry)

        async with async_session_factory() as db:
            await validate(db, None, entry=False)

        async def acquired(lease):
            nonlocal pid
            pid = await lease.scalar(text("select pg_backend_pid()"))
            await lease.commit()
            async with async_session_factory() as db:
                b = await guard(db, False)
                base = await pilot_risk_epoch.load(db, settings.gate_scope, b["desk"], b["account"])
                hold = await pilot.original_hold(db, settings.gate_scope, b["desk"], b["account"])
            await pilot.corroborate(
                async_session_factory,
                settings.gate_scope,
                b["desk"],
                b["account"],
                await account_sample(b["account"]),
                lambda: datetime.now(UTC),
                hold=hold,
                legacy=base["legacyCommissioning"],
            )

        async def next_tick(lease):
            await wait(sock)
            require(pid == await lease.scalar(text("select pg_backend_pid()")))
            await lease.commit()
            async with async_session_factory() as db:
                await guard(db, False)

        token = momentum_worker.portable_fence.set(guard)
        try:
            await main(on_lease=acquired, next_pulse=next_tick)
        finally:
            momentum_worker.portable_fence.reset(token)
