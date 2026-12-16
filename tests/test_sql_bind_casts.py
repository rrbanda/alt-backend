"""Guard against ``:param::type`` inside SQLAlchemy ``text()``.

SQLAlchemy's text() bind regex is ``(?<![:\\w\\x5c]):(\\w+)(?!:)`` — a name that is
followed by ``:`` is NOT treated as a bind parameter, so ``:lp::text`` is sent to
asyncpg verbatim and Postgres raises ``syntax error at or near ":"``. This was the
root cause of ``entry_command_limit_update_failed`` (orb_entry retest limit patch).
Use ``CAST(:param AS type)`` instead.
"""

from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.dialects import postgresql

_ROOT = Path(__file__).resolve().parents[1]
# A bind-style name (colon not preceded by ':' / word char) immediately followed by '::'.
_BAD = re.compile(r"(?<![:\w\\]):[A-Za-z_]\w*::")


def _python_sources() -> list[Path]:
    out: list[Path] = []
    for sub in ("app", "backtest", "ops", "scripts"):
        base = _ROOT / sub
        if base.exists():
            out.extend(p for p in base.rglob("*.py") if "__pycache__" not in p.parts)
    return out


def test_no_bind_param_followed_by_pg_cast_anywhere() -> None:
    offenders: list[str] = []
    for path in _python_sources():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if _BAD.search(line):
                offenders.append(f"{path.relative_to(_ROOT)}:{lineno}: {line.strip()}")
    assert not offenders, "use CAST(:x AS type) instead of :x::type\n" + "\n".join(offenders)


def test_scanner_detects_the_original_bug() -> None:
    assert _BAD.search("jsonb_build_object('limit_price', :lp::text)")
    assert not _BAD.search("(c.body->>'activateBefore')::timestamptz")
    assert not _BAD.search("system_identifier::text")
    assert not _BAD.search("'[]'::jsonb")


def test_entry_limit_patch_compiles_with_asyncpg_bind() -> None:
    """Compile the exact orb_entry statement with the asyncpg dialect: both params bound."""
    import inspect

    from app import orb_entry

    src = inspect.getsource(orb_entry)
    m = re.search(r'text\("""(UPDATE orb_commands\s+SET payload = payload \|\|.*?)"""\)', src, re.S)
    assert m, "entry limit patch statement not found in orb_entry"
    stmt = text(m.group(1))
    compiled = str(stmt.compile(dialect=postgresql.asyncpg.dialect()))
    assert "::" not in compiled
    assert ":lp" not in compiled and ":pid" not in compiled
    # asyncpg dialect renders numbered positional binds ($1, $2)
    assert "$1" in compiled and "$2" in compiled
    assert set(stmt.compile(dialect=postgresql.asyncpg.dialect()).params) == {"lp", "pid"}


def test_original_form_would_have_left_literal_colon() -> None:
    broken = text("UPDATE t SET p = p || jsonb_build_object('k', :lp::text) WHERE id = :pid")
    compiled = str(broken.compile(dialect=postgresql.asyncpg.dialect()))
    assert ":lp::text" in compiled  # demonstrates the root cause
