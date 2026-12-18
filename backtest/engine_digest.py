"""Engine pinning by code digest (experiment-loop contract v1.4).

``engine_digest`` is a sha256 (64 hex) over every input that can change a backtest
result, so two runs with equal digests are reproductions of each other even when
origin/main moved for unrelated reasons (docs, routers, CI, ...):

* the source of every repo-local module reachable from the engine entry points
  (``ENTRY_POINTS``) — backtest/ modules and the app/ modules they import (alt_orb,
  orb_portfolio, orb_utilities, live pure functions, ...), plus every parent package
  ``__init__.py`` that importing them executes. Excluded: the runner itself, the
  promoter and CLI glue (``EXCLUDED``);
* ``uv.lock`` (or ``absent``) and the installed distributions of the running
  interpreter (``name==version``, sorted, + Python major.minor) — the lockfile is not
  tracked, so the environment actually used is pinned too;
* the data digest (``data_digest``: manifest.json + a fingerprint of every cache file,
  or ``none``).

Module walk: the engine uses function-level (lazy) imports, so a ``sys.modules`` walk
after importing the entry points would miss most of them (universe → app.research.alt_orb
is only imported when a day runs). The walk is therefore static: every ``import`` /
``from ... import`` statement anywhere in a module (including inside functions, plus
literal ``importlib.import_module("...")`` / ``__import__("...")`` calls) is resolved
against the repo root and followed transitively. It is a superset of what a
``sys.modules`` walk after a full run sees, and new engine modules (e.g.
backtest/live_entry.py) are picked up as soon as anything in the closure imports them.

Lines ``"<repo-relative path>\\0<sha256(file bytes)>\\n"`` are sorted by path and
hashed, followed by ``"uv.lock\\0..."``, ``"python-env\\0..."`` and
``"data-manifest\\0..."`` lines.
"""

from __future__ import annotations

import ast
import hashlib
import os
import sys
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# What the runner executes to produce results: the engine, the candidate builder and the
# override → RunConfig mapping.
ENTRY_POINTS: tuple[str, ...] = (
    "backtest.engine",
    "backtest.universe",
    "backtest.experiment_catalog",
    "backtest.experiment_metrics",  # the posted per-arm metrics + daily series
    "backtest.metrics",
    "backtest.calendar",            # trading-day calendar for splits / daily series
)
# Never part of the digest (and not followed): runner, promoter, CLI glue, this file.
EXCLUDED: frozenset[str] = frozenset({
    "backtest/experiment_runner.py",          # pre-split path (kept for older pinned trees)
    "backtest/experiment_promoter.py",
    "backtest/cli.py",
    "backtest/engine_digest.py",
    "backtest/__main__.py",
})


# Excluded packages (every file under them): the runner package.
EXCLUDED_PACKAGES: tuple[str, ...] = ("backtest/experiment_runner/",)


def _module_file(repo: Path, name: str) -> Path | None:
    base = repo.joinpath(*name.split("."))
    for cand in (base.with_suffix(".py"), base / "__init__.py"):
        if cand.is_file():
            return cand
    return None


def _rel(repo: Path, p: Path) -> str:
    return p.relative_to(repo).as_posix()


def _imported_names(tree: ast.AST, module: str, is_package: bool) -> set[str]:
    """Every module name a source file may import (absolute names, unresolved)."""
    names: set[str] = set()
    pkg_parts = module.split(".") if is_package else module.split(".")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                keep = len(pkg_parts) - (node.level - 1)
                if keep < 0:
                    continue
                parts = pkg_parts[:keep] + (node.module.split(".") if node.module else [])
                base = ".".join(parts)
            else:
                base = node.module or ""
            if base:
                names.add(base)
            for alias in node.names:
                if alias.name != "*":
                    names.add(f"{base}.{alias.name}" if base else alias.name)
        elif isinstance(node, ast.Call) and node.args:
            fn = node.func
            fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
            arg = node.args[0]
            if fname in ("import_module", "__import__") and isinstance(arg, ast.Constant) \
                    and isinstance(arg.value, str):
                names.add(arg.value)
    # `import a.b.c` / `from a.b import c` execute a/__init__.py and a/b/__init__.py too
    expanded: set[str] = set()
    for n in names:
        parts = n.split(".")
        expanded.update(".".join(parts[:i]) for i in range(1, len(parts) + 1))
    return expanded


def engine_source_files(repo: Path = REPO_ROOT,
                        entry_points: Iterable[str] = ENTRY_POINTS) -> list[str]:
    """Sorted repo-relative paths of every module in the engine's import closure."""
    repo = repo.resolve()
    seen: set[str] = set()
    found: dict[str, Path] = {}
    queue: list[str] = []
    for ep in entry_points:
        parts = ep.split(".")
        queue.extend(".".join(parts[:i]) for i in range(1, len(parts) + 1))
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        seen.add(name)
        path = _module_file(repo, name)
        if path is None:
            continue  # third-party / stdlib (pinned through the environment line)
        rel = _rel(repo, path)
        if rel in EXCLUDED or rel.startswith(EXCLUDED_PACKAGES):
            continue
        found[rel] = path
        tree = ast.parse(path.read_bytes(), filename=str(path))
        queue.extend(_imported_names(tree, name, path.name == "__init__.py") - seen)
    return sorted(found)


def python_env_fingerprint() -> str:
    """Installed distributions of the running interpreter + Python major.minor."""
    from importlib import metadata  # noqa: PLC0415
    dists = sorted({f"{(d.metadata['Name'] or '').lower()}=={d.version}"
                    for d in metadata.distributions()})
    blob = f"python=={sys.version_info.major}.{sys.version_info.minor}\n" + "\n".join(dists)
    return hashlib.sha256(blob.encode()).hexdigest()


EDGE_BYTES = 64 * 1024


def file_fingerprint(p: Path) -> str:
    """sha256 over size + first 64 KiB + last 64 KiB.

    Cheap enough for the whole cache (~1.8k files / ~1.2 GB → ~0.2 GB read) and, for
    parquet, the tail holds the footer (schema, row-group row counts, column statistics
    and offsets), so a rewrite that adds or changes rows changes the fingerprint even when
    the size happens to match. mtime is deliberately not used (copies/touches change it,
    in-place rewrites can preserve it)."""
    size = p.stat().st_size
    h = hashlib.sha256(str(size).encode() + b"\0")
    with open(p, "rb") as f:
        h.update(f.read(EDGE_BYTES))
        if size > EDGE_BYTES:
            f.seek(max(EDGE_BYTES, size - EDGE_BYTES))
            h.update(f.read(EDGE_BYTES))
    return h.hexdigest()


def data_digest(data_root: Path | None = None) -> str | None:
    """Digest of the bar cache: manifest.json bytes + ``"<rel path>\0<fingerprint>\n"``
    for every other file (sorted; temp and hidden files skipped). None when there is no
    manifest (→ no baseline caching). Files rewritten without a manifest update (e.g. an
    older download_minute_extra) still change it."""
    if data_root is None:
        from backtest.cache import DATA_ROOT  # noqa: PLC0415
        data_root = DATA_ROOT
    manifest = data_root / "manifest.json"
    if not manifest.is_file():
        return None
    h = hashlib.sha256(b"manifest\0" + _sha(manifest).encode() + b"\n")
    files: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(data_root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in filenames:
            if name.startswith(".") or name.endswith(".tmp") or ".tmp." in name:
                continue
            path = Path(dirpath) / name
            rel = path.relative_to(data_root).as_posix()
            if rel != "manifest.json":
                files.append((rel, path))
    for rel, path in sorted(files):
        h.update(f"{rel}\0{file_fingerprint(path)}\n".encode())
    return h.hexdigest()


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def engine_digest(data_manifest_digest: str | None, repo: Path = REPO_ROOT, *,
                  entry_points: Iterable[str] = ENTRY_POINTS,
                  env_fingerprint: str | None = None) -> str:
    """64-hex engine digest (see module docstring for exactly what is hashed)."""
    repo = repo.resolve()
    h = hashlib.sha256()
    for rel in engine_source_files(repo, entry_points):
        h.update(f"{rel}\0{_sha(repo / rel)}\n".encode())
    lock = repo / "uv.lock"
    h.update(f"uv.lock\0{_sha(lock) if lock.is_file() else 'absent'}\n".encode())
    env = env_fingerprint if env_fingerprint is not None else python_env_fingerprint()
    h.update(f"python-env\0{env}\n".encode())
    h.update(f"data-manifest\0{data_manifest_digest or 'none'}\n".encode())
    return h.hexdigest()
