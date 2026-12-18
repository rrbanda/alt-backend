"""Shared fakes for the characterization tests (no DB, no broker, no network).

FakeDB records every SQL statement (normalized whitespace) with its bind params and the
transaction it ran in, and answers queries from substring rules. FakeSessions stands in
for ``async_session_factory`` (both ``_sessions()`` and ``_sessions.begin()``), and
``patch_sessions`` installs it in EVERY ``app.orb_*`` module that holds its own
``_sessions`` reference (CLAUDE.md: patch each module independently).
"""

from __future__ import annotations

import contextlib
import importlib
import re
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

ORB_MODULES_WITH_SESSIONS = (
    "app.orb_entry",
    "app.orb_persist_entry",
    "app.orb_signal",
    "app.orb_risk",
    "app.orb_monitor",
    "app.orb_fills",
    "app.orb_stops",
    "app.orb_cleanup",
    "app.orb_restore",
    "app.orb_worker",
    "app.orb_eod",
    "app.orb_session",
    "app.orb_or_collection",
    "app.orb_universe",
    "app.orb_scan",
)


def norm(sql: Any) -> str:
    return re.sub(r"\s+", " ", str(sql)).strip()


@dataclass
class Call:
    kind: str  # "execute" | "scalar"
    sql: str
    params: dict[str, Any] | None
    txn: int  # 1-based index of the context manager that yielded the db
    begin: bool  # True for _sessions.begin(), False for _sessions()


class FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = list(rows)

    def mappings(self) -> FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar(self) -> Any:
        return self._rows[0] if self._rows else None


Rule = tuple[str, Any]  # (substring of normalized SQL, value | callable | Exception)


class FakeDB:
    """Answers ``execute`` (rows) and ``scalar`` (value) from substring rules.

    The first rule whose substring occurs in the normalized SQL wins. A value may be an
    Exception (raised), a callable ``(sql, params) -> value`` or a plain value. A
    ``list`` given through ``seq()`` is consumed one element per matching call.
    """

    def __init__(
        self,
        rows: list[Rule] | None = None,
        scalars: list[Rule] | None = None,
    ) -> None:
        self.row_rules: list[Rule] = list(rows or [])
        self.scalar_rules: list[Rule] = list(scalars or [])
        self.calls: list[Call] = []
        self._ctx_stack: list[tuple[int, bool]] = []
        self.txn_count = 0

    # -- rule resolution ---------------------------------------------------------
    @staticmethod
    def _resolve(rules: list[Rule], sql: str, params: Any, default: Any) -> Any:
        for sub, val in rules:
            if sub in sql:
                if isinstance(val, BaseException):
                    raise val
                if isinstance(val, _Seq):
                    val = val.next()
                    if isinstance(val, BaseException):
                        raise val
                    return val
                if callable(val):
                    return val(sql, params)
                return val
        return default

    def _record(self, kind: str, stmt: Any, params: Any) -> str:
        sql = norm(stmt)
        txn, begin = self._ctx_stack[-1] if self._ctx_stack else (0, False)
        self.calls.append(Call(kind, sql, dict(params) if params else params, txn, begin))
        return sql

    async def execute(self, stmt: Any, params: Any = None) -> FakeResult:
        sql = self._record("execute", stmt, params)
        return FakeResult(self._resolve(self.row_rules, sql, params, []))

    async def scalar(self, stmt: Any, params: Any = None) -> Any:
        sql = self._record("scalar", stmt, params)
        return self._resolve(self.scalar_rules, sql, params, None)

    # -- inspection helpers --------------------------------------------------------
    def sqls(self) -> list[str]:
        return [c.sql for c in self.calls]

    def find(self, sub: str) -> list[Call]:
        return [c for c in self.calls if sub in c.sql]

    def one(self, sub: str) -> Call:
        hits = self.find(sub)
        assert len(hits) == 1, f"expected exactly one SQL containing {sub!r}, got {len(hits)}"
        return hits[0]


class _Seq:
    def __init__(self, values: list[Any]) -> None:
        self._values = list(values)

    def next(self) -> Any:
        assert self._values, "FakeDB seq() exhausted"
        return self._values.pop(0) if len(self._values) > 1 else self._values[0]


def seq(*values: Any) -> _Seq:
    """Successive answers for the same rule; the last one repeats."""
    return _Seq(list(values))


class FakeSessions:
    """Replacement for ``app.database.async_session_factory``."""

    def __init__(self, db: FakeDB) -> None:
        self.db = db

    @asynccontextmanager
    async def _ctx(self, begin: bool):  # type: ignore[no-untyped-def]
        self.db.txn_count += 1
        self.db._ctx_stack.append((self.db.txn_count, begin))
        try:
            yield self.db
        finally:
            self.db._ctx_stack.pop()

    def __call__(self):  # type: ignore[no-untyped-def]
        return self._ctx(False)

    def begin(self):  # type: ignore[no-untyped-def]
        return self._ctx(True)


@contextlib.contextmanager
def patch_sessions(factory: Any) -> Iterator[None]:
    with contextlib.ExitStack() as stack:
        for mod_name in ORB_MODULES_WITH_SESSIONS:
            mod = importlib.import_module(mod_name)
            if hasattr(mod, "_sessions"):
                stack.enter_context(patch.object(mod, "_sessions", factory))
        yield


def heads(db: FakeDB, n: int = 3) -> list[str]:
    """First n whitespace tokens of every recorded statement (an order fingerprint)."""
    return [" ".join(c.sql.split(" ")[:n]) for c in db.calls]
