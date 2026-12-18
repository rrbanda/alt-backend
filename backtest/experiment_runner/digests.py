"""Provenance: engine ref, data digest, baseline digest / cache key and the cached
baseline day records."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import subprocess
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from backtest.config import RunConfig
from backtest.engine_digest import data_digest as compute_data_digest
from backtest.experiment_runner.common import REPO_ROOT

# ---------------------------------------------------------------------------
# Provenance: engine ref, data digest, baseline cache
# ---------------------------------------------------------------------------


_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_SHA64 = re.compile(r"^[0-9a-f]{64}$")


class UncleanCheckout(Exception):
    """The engine checkout is not a clean tree at origin/main — refuse to benchmark."""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, timeout=30).stdout


def pinned_engine_ref(repo: Path = REPO_ROOT) -> str:
    """Full 40-hex sha of a CLEAN checkout whose HEAD is origin/main; else raise.

    Defense in depth behind ops/experiment-nightly.sh (which prepares the dedicated
    runner worktree): results must be reproducible from the reported sha alone, so a
    working copy with local changes, untracked files or a non-main HEAD never runs.
    """
    try:
        head = _git(repo, "rev-parse", "HEAD").strip()
        main = _git(repo, "rev-parse", "refs/remotes/origin/main").strip()
        dirty = _git(repo, "status", "--porcelain").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise UncleanCheckout(f"cannot inspect git checkout {repo}: {exc}") from exc
    problems = []
    if dirty:
        problems.append(f"{len(dirty.splitlines())} uncommitted/untracked paths")
    if head != main:
        problems.append(f"HEAD {head[:12]} != origin/main {main[:12]}")
    if not _SHA40.match(head):
        problems.append(f"HEAD {head!r} is not a 40-hex sha")
    if problems:
        raise UncleanCheckout(f"{repo}: " + "; ".join(problems)
                              + " (run via ops/experiment-nightly.sh)")
    return head


def describe_ref(repo: Path = REPO_ROOT) -> str:
    """Informational ref for local-only output (--print-catalog / --dry-run): never
    posted to alt-agi."""
    try:
        sha = _git(repo, "rev-parse", "HEAD").strip()
        dirty = _git(repo, "status", "--porcelain").strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{sha}-dirty" if dirty else sha


def data_manifest_digest(data_root: Path | None = None) -> str | None:
    """Data digest of BACKTEST_DATA_DIR (manifest + per-file fingerprint; None when there
    is no manifest → no caching). See backtest.engine_digest.data_digest."""
    return compute_data_digest(data_root)


def baseline_digest(cfg: RunConfig) -> str:
    """sha256 of the baseline's effective StrategyParams (contract v1.3) plus the sizing
    equity and compounding flag (account scale), independent of the run window / name so
    primary and replication share it — a replication sized at a different equity shows up
    as "baseline changed" at alt-agi and fails closed."""
    eff = {**dataclasses.asdict(cfg.params), "initial_equity": str(cfg.initial_equity),
           "compounding": bool(cfg.compounding)}
    blob = json.dumps(eff, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def baseline_cache_key(cfg: RunConfig, engine_digest: str,
                       ambiguity_mode: str | None = None, corner: str | None = None) -> str:
    """Contract v1.4: (engine_digest, baseline_digest, window) + v1.5 ambiguity_mode /
    v1.6 corner name. The engine digest already covers the code, environment and data
    manifest; engine_ref is deliberately absent so an unrelated commit on main does not
    invalidate the cache. The mode / corner is keyed explicitly (not only through
    baseline_digest); neither (engine without brackets) keeps the v1.4 key."""
    key: dict[str, Any] = {"engine_digest": engine_digest,
                           "baseline_digest": baseline_digest(cfg),
                           "start": cfg.start.isoformat(), "end": cfg.end.isoformat()}
    if ambiguity_mode is not None:
        key["ambiguity_mode"] = ambiguity_mode
    if corner is not None:
        key["corner"] = corner
    blob = json.dumps(key, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


_TRADE_KEYS = ("r_multiple", "net_pnl", "side", "commission", "fees", "slippage_cost")


def _dump_days(days: list[Any]) -> list[dict[str, Any]]:
    return [{"date": str(d.date), "equity_start": str(d.equity_start),
             "equity_end": str(d.equity_end),
             "trades": [{k: str(getattr(t, k)) for k in _TRADE_KEYS} for t in d.trades]}
            for d in days]


def _load_days(raw: list[dict[str, Any]]) -> list[Any]:
    return [SimpleNamespace(date=d["date"], equity_start=Decimal(d["equity_start"]),
                            equity_end=Decimal(d["equity_end"]),
                            trades=[SimpleNamespace(**t) for t in d["trades"]])
            for d in raw]
