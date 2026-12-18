"""Migration 0078 drops exactly the ALT-MOM-01 schema, and nothing still uses it."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "migrations" / "versions"
MIGRATION = VERSIONS / "0078_drop_alt_mom_tables.py"

# Tables created anywhere in the ALT-MOM-era migrations 0037..0065.
_CREATE = re.compile(
    r"""create_table\(\s*["']([a-z0-9_]+)["']"""
    r"""|create\s+table\s+(?:if\s+not\s+exists\s+)?(?:public\.)?([a-z0-9_]+)""",
    re.IGNORECASE,
)
_SA_FK = re.compile(r"""ForeignKey\(\s*["']([a-z0-9_]+)\.""")
_SQL_FK = re.compile(r"references\s+(?:public\.)?([a-z0-9_]+)", re.IGNORECASE)


def _load():
    spec = importlib.util.spec_from_file_location("m0078", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _mom_migrations() -> list[Path]:
    return [p for p in sorted(VERSIONS.glob("0*.py")) if "0037" <= p.name[:4] <= "0065"]


def _created_by(paths: list[Path]) -> set[str]:
    names: set[str] = set()
    for path in paths:
        for a, b in _CREATE.findall(path.read_text()):
            names.add((a or b).lower())
    return names


def test_drop_list_is_exactly_the_tables_created_by_0037_to_0065():
    m = _load()
    assert len(m.DROPPED_TABLES) == len(set(m.DROPPED_TABLES))
    created = _created_by(_mom_migrations())
    assert set(m.DROPPED_TABLES) == created


def test_no_orb_or_pre_mom_table_is_dropped():
    m = _load()
    earlier = [p for p in sorted(VERSIONS.glob("0*.py")) if p.name[:4] < "0037"]
    later = [p for p in sorted(VERSIONS.glob("0*.py")) if "0066" <= p.name[:4] < "0078"]
    kept = _created_by(earlier) | _created_by(later)
    assert not kept & set(m.DROPPED_TABLES)
    assert not [t for t in m.DROPPED_TABLES if t.startswith("orb_")]


def test_dependents_are_dropped_before_the_tables_they_reference():
    m = _load()
    position = {t: i for i, t in enumerate(m.DROPPED_TABLES)}
    for path in _mom_migrations():
        text = path.read_text()
        # Split per created table so each FK is attributed to the table defining it.
        starts = [(mt.start(), (mt.group(1) or mt.group(2)).lower()) for mt in _CREATE.finditer(text)]
        for i, (start, table) in enumerate(starts):
            end = starts[i + 1][0] if i + 1 < len(starts) else len(text)
            body = text[start:end]
            for parent in set(_SA_FK.findall(body)) | {p.lower() for p in _SQL_FK.findall(body)}:
                if parent in position and parent != table:
                    assert position[table] < position[parent], (table, parent)


def test_explicit_drops_without_cascade_and_forward_only():
    source = MIGRATION.read_text()
    assert "CASCADE" not in source.upper().replace("NO CASCADE", "")
    m = _load()
    assert m.down_revision == "0077_orb_liquidity_volume"
    with pytest.raises(NotImplementedError):
        m.downgrade()


def test_upgrade_issues_only_if_exists_drops():
    m = _load()
    statements: list[str] = []

    class _Op:
        def execute(self, sql: str) -> None:
            statements.append(sql)

    m.op = _Op()
    m.upgrade()
    assert statements
    assert all(re.match(r"DROP (TABLE|VIEW|FUNCTION|TRIGGER|SCHEMA) IF EXISTS ", s) for s in statements)
    assert not [s for s in statements if "*" in s or "%" in s or "CASCADE" in s.upper()]
    dropped = [s.split()[-1].removeprefix("public.") for s in statements if s.startswith("DROP TABLE")]
    assert dropped == list(m.DROPPED_TABLES)
    # The only object touched on a kept table is the MOM interlock trigger on trading_gates.
    triggers = [s for s in statements if s.startswith("DROP TRIGGER")]
    assert triggers == ["DROP TRIGGER IF EXISTS validation_gate_interlock ON public.trading_gates"]


def test_setup_db_expects_the_new_head():
    # 0078 is no longer the head; setup_db.py must pin whatever the single head is.
    setup_db = (ROOT / "ops" / "portable" / "setup_db.py").read_text()
    heads = {
        re.search(r'^revision\b[^=]*=\s*["\']([^"\']+)', p.read_text(), re.M).group(1)
        for p in VERSIONS.glob("0*.py")
    }
    downs = {
        m.group(1)
        for p in VERSIONS.glob("0*.py")
        if (m := re.search(r'^down_revision\b[^=]*=\s*["\']([^"\']+)', p.read_text(), re.M))
    }
    assert "0078_drop_alt_mom_tables" in downs  # a later migration builds on 0078
    (head,) = heads - downs
    assert setup_db.count(f'"{head}"') == 1


def test_orm_metadata_has_no_dropped_table():
    import app.models  # noqa: F401
    from app.database import Base

    for module in sorted((ROOT / "app" / "models").glob("*.py")):
        importlib.import_module(f"app.models.{module.stem}")
    assert not set(Base.metadata.tables) & set(_load().DROPPED_TABLES)


_SOURCE_DIRS = ("app", "backtest", "scripts", "ops", "kube", "ansible", "tests", "contracts")
_SOURCE_FILES = ("migrations/env.py", "docker-compose.yml", "compose.dev.yaml")
_SUFFIXES = {".py", ".sql", ".yaml", ".yml", ".sh", ".j2", ".json", ".toml", ".cfg", ".ini"}


def test_no_source_file_references_a_dropped_object():
    m = _load()
    names = (
        list(m.DROPPED_TABLES)
        + list(m.DROPPED_VIEWS)
        + [f.removesuffix("()") for f in m.DROPPED_FUNCTIONS]
        + ["validation_gate_interlock", "risk_capture"]
    )
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, names)) + r")\b")
    files = [ROOT / f for f in _SOURCE_FILES]
    for d in _SOURCE_DIRS:
        files += [p for p in (ROOT / d).rglob("*") if p.is_file() and p.suffix in _SUFFIXES]
    this = Path(__file__).resolve()
    hits = [
        f"{p.relative_to(ROOT)}: {match.group(1)}"
        for p in files
        if p.resolve() != this and p.exists()
        for match in pattern.finditer(p.read_text(errors="ignore"))
    ]
    assert hits == []
