"""orb-worker single-instance lock and graceful-shutdown entrypoint.

Two workers on one account would double every order; orchestrators can start a second
one (rolling update, stuck pod + replacement). The worker holds a Postgres advisory
lock for its whole life and stops trading the moment it can no longer prove it holds it.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from app import orb_worker


class _Result:
    def __init__(self, value):
        self._v = value

    def scalar(self):
        return self._v


class _Conn:
    def __init__(self, lock_results, watchdog_results=None):
        self.lock_results = list(lock_results)
        self.watchdog_results = list(watchdog_results or [])
        self.closed = False
        self.sql: list[str] = []

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.sql.append(sql)
        if "pg_try_advisory_lock" in sql:
            return _Result(self.lock_results.pop(0))
        r = self.watchdog_results.pop(0)
        if isinstance(r, Exception):
            raise r
        return _Result(r)

    async def close(self):
        self.closed = True


class _Engine:
    def __init__(self, conns):
        self.conns = list(conns)
        self.opened: list[_Conn] = []

    async def connect(self):
        c = self.conns.pop(0)
        self.opened.append(c)
        return c


async def test_lock_waits_while_another_worker_holds_it(monkeypatch):
    monkeypatch.setattr(orb_worker, "WORKER_LOCK_RETRY_SECONDS", 0)
    busy1, busy2, free = _Conn([False]), _Conn([False]), _Conn([True])
    eng = _Engine([busy1, busy2, free])
    conn = await orb_worker._acquire_worker_lock(eng)
    assert conn is free and not free.closed
    assert busy1.closed and busy2.closed          # failed attempts release their session
    assert "hashtextextended" in free.sql[0]


async def test_watchdog_raises_when_lock_session_is_gone(monkeypatch):
    monkeypatch.setattr(orb_worker, "WORKER_LOCK_WATCHDOG_SECONDS", 0)
    with pytest.raises(orb_worker.WorkerLockLost):
        await orb_worker._watch_worker_lock(_Conn([], watchdog_results=[1, 1, 0]))
    with pytest.raises(orb_worker.WorkerLockLost):
        await orb_worker._watch_worker_lock(_Conn([], watchdog_results=[OSError("conn reset")]))


async def test_main_stops_trading_and_fails_when_lock_is_lost(monkeypatch):
    monkeypatch.setattr(orb_worker, "WORKER_LOCK_WATCHDOG_SECONDS", 0)
    conn = _Conn([True], watchdog_results=[0])
    trading_cancelled = asyncio.Event()

    async def fake_main_loop():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            trading_cancelled.set()
            raise

    async def fake_heartbeat():
        await asyncio.sleep(3600)

    async def fake_acquire(engine=None):
        return conn

    with patch.object(orb_worker, "_authorized", return_value=True), \
         patch.object(orb_worker, "_configure_worker_logging"), \
         patch.object(orb_worker, "_acquire_worker_lock", fake_acquire), \
         patch.object(orb_worker, "_main_loop", fake_main_loop), \
         patch.object(orb_worker, "_health_heartbeat", fake_heartbeat):
        with pytest.raises(orb_worker.WorkerLockLost):
            await orb_worker.main()
    assert trading_cancelled.is_set()            # trading stopped before exiting
    assert conn.closed


async def test_main_returns_normally_when_trading_loop_ends(monkeypatch):
    conn = _Conn([True])

    async def fake_main_loop():
        return None

    async def fake_heartbeat():
        await asyncio.sleep(3600)

    async def fake_acquire(engine=None):
        return conn

    monkeypatch.setattr(orb_worker, "WORKER_LOCK_WATCHDOG_SECONDS", 3600)
    with patch.object(orb_worker, "_authorized", return_value=True), \
         patch.object(orb_worker, "_configure_worker_logging"), \
         patch.object(orb_worker, "_acquire_worker_lock", fake_acquire), \
         patch.object(orb_worker, "_main_loop", fake_main_loop), \
         patch.object(orb_worker, "_health_heartbeat", fake_heartbeat):
        await orb_worker.main()
    assert conn.closed


def test_container_entrypoint_installs_sigterm_handler():
    """runtime.py used a bare asyncio.run(main()), so SIGTERM killed the worker with no
    cleanup. It must go through orb_worker.run() → _run_with_sigterm()."""
    src = (Path(__file__).resolve().parents[1] / "ops" / "portable" / "runtime.py").read_text()
    block = src[src.index('elif role == "orb-worker":'):]
    block = block[: block.index("elif role ==", 10)]
    code = "\n".join(ln for ln in block.splitlines() if not ln.strip().startswith("#"))
    assert "orb_run()" in code and "asyncio.run(" not in code
    assert orb_worker.run.__code__.co_names.count("_run_with_sigterm") == 1


def test_worker_pod_allows_graceful_shutdown():
    import yaml

    docs = yaml.safe_load_all(
        (Path(__file__).resolve().parents[1] / "kube" / "services.yaml").read_text())
    pod = next(d for d in docs if d and d.get("metadata", {}).get("name") == "orb-worker")
    assert pod["spec"]["terminationGracePeriodSeconds"] >= 60
