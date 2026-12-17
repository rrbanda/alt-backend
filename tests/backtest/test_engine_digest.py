"""engine_digest (contract v1.4): what is hashed and what is not."""
from __future__ import annotations

from pathlib import Path

from backtest import engine_digest as ed

FILES = {
    "backtest/__init__.py": "",
    "backtest/engine.py": (
        "import json\n"
        "def run():\n"
        "    from backtest.fills import fill  # lazy import is followed\n"
        "    from .universe import build\n"
        "    return fill(build())\n"),
    "backtest/fills.py": "from app.research import alt_orb\ndef fill(x):\n    return x\n",
    "backtest/universe.py": (
        "import importlib\n"
        "def build():\n"
        "    return importlib.import_module('backtest.live_entry')\n"),
    "backtest/live_entry.py": "from app import orb_utilities as u\n",
    "backtest/experiment_runner.py": "from backtest import engine\n",
    "backtest/cli.py": "from backtest import experiment_runner\n",
    "backtest/report.py": "X = 1\n",
    "app/__init__.py": "",
    "app/orb_utilities.py": "def macro():\n    return []\n",
    "app/research/__init__.py": "",
    "app/research/alt_orb.py": "def rvol():\n    return 1\n",
    "app/routers/__init__.py": "",
    "app/routers/orb.py": "from backtest import engine\n",
    "docs/README.md": "docs\n",
}
EPS = ("backtest.engine", "backtest.universe")


def _repo(tmp_path: Path) -> Path:
    for rel, text in FILES.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    (tmp_path / "uv.lock").write_text("version = 1\n")
    return tmp_path


def _digest(repo: Path, data: str | None = "m1") -> str:
    return ed.engine_digest(data, repo, entry_points=EPS, env_fingerprint="env1")


def test_closure_follows_lazy_relative_and_importlib_imports(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert ed.engine_source_files(repo, EPS) == [
        "app/__init__.py", "app/orb_utilities.py", "app/research/__init__.py",
        "app/research/alt_orb.py", "backtest/__init__.py", "backtest/engine.py",
        "backtest/fills.py", "backtest/live_entry.py", "backtest/universe.py"]


def test_digest_is_64_hex_and_deterministic(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    d = _digest(repo)
    assert len(d) == 64 and int(d, 16) >= 0 and d == _digest(repo)


def test_unrelated_file_edits_do_not_change_digest(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = _digest(repo)
    (repo / "docs/README.md").write_text("changed\n")
    (repo / "app/routers/orb.py").write_text("# router change\n")
    (repo / "backtest/experiment_runner.py").write_text("# runner change\n")
    (repo / "backtest/report.py").write_text("X = 2\n")
    (repo / "app/new_module.py").write_text("Y = 1\n")
    assert _digest(repo) == before


def test_engine_file_edits_change_digest(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = _digest(repo)
    for rel in ("backtest/fills.py", "app/orb_utilities.py", "backtest/live_entry.py",
                "app/research/__init__.py"):
        p = repo / rel
        old = p.read_text()
        p.write_text(old + "# edit\n")
        assert _digest(repo) != before, rel
        p.write_text(old)
    assert _digest(repo) == before


def test_new_engine_module_is_picked_up(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = _digest(repo)
    (repo / "backtest/macro_calendar.py").write_text("DATES = []\n")
    assert _digest(repo) == before  # not imported yet
    (repo / "backtest/live_entry.py").write_text(
        FILES["backtest/live_entry.py"] + "from backtest.macro_calendar import DATES\n")
    assert "backtest/macro_calendar.py" in ed.engine_source_files(repo, EPS)
    mid = _digest(repo)
    (repo / "backtest/macro_calendar.py").write_text("DATES = [1]\n")
    assert len({before, mid, _digest(repo)}) == 3


def test_uv_lock_env_and_data_manifest_change_digest(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = _digest(repo)
    (repo / "uv.lock").write_text("version = 2\n")
    assert _digest(repo) != before
    (repo / "uv.lock").unlink()
    assert _digest(repo) != before
    (repo / "uv.lock").write_text("version = 1\n")
    assert _digest(repo) == before
    assert _digest(repo, data="m2") != before
    assert _digest(repo, data=None) != before
    assert ed.engine_digest("m1", repo, entry_points=EPS, env_fingerprint="env2") != before


def test_real_repo_closure() -> None:
    files = ed.engine_source_files()
    for rel in ("backtest/engine.py", "backtest/universe.py", "backtest/config.py",
                "backtest/fills.py", "app/research/alt_orb.py"):
        assert rel in files
    assert not any(f.startswith(("app/routers/", "tests/", "docs/")) for f in files)
    assert not set(files) & ed.EXCLUDED


def test_metrics_modules_are_in_the_closure(tmp_path: Path) -> None:
    files = ed.engine_source_files()
    assert {"backtest/metrics.py", "backtest/experiment_metrics.py"} <= set(files)
    # editing metrics.py changes the digest (fake repo with the real entry-point shape)
    repo = _repo(tmp_path)
    (repo / "backtest/metrics.py").write_text("def compute_metrics():\n    return 1\n")
    (repo / "backtest/experiment_metrics.py").write_text(
        "from backtest.metrics import compute_metrics\n")
    eps = (*EPS, "backtest.experiment_metrics")
    before = ed.engine_digest("m1", repo, entry_points=eps, env_fingerprint="e")
    (repo / "backtest/metrics.py").write_text("def compute_metrics():\n    return 2\n")
    assert ed.engine_digest("m1", repo, entry_points=eps, env_fingerprint="e") != before


def _data(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    (root / "minute" / "2022").mkdir(parents=True)
    (root / "manifest.json").write_text('{"minute": {}}')
    (root / "minute" / "2022" / "2022-01-03.parquet").write_bytes(b"A" * 200_000 + b"FOOTER1")
    (root / "daily.parquet").write_bytes(b"small")
    return root


def test_data_digest_tracks_files_not_only_the_manifest(tmp_path: Path) -> None:
    root = _data(tmp_path)
    before = ed.data_digest(root)
    assert before and len(before) == 64 and ed.data_digest(root) == before
    big = root / "minute" / "2022" / "2022-01-03.parquet"
    big.write_bytes(b"A" * 200_000 + b"FOOTER2")  # same size, new footer, manifest unchanged
    changed = ed.data_digest(root)
    assert changed != before
    (root / "minute" / "2022" / "2022-01-04.parquet").write_bytes(b"new day")
    assert ed.data_digest(root) != changed
    (root / "minute" / "2022" / "2022-01-04.parquet").unlink()
    (root / "x.parquet.tmp").write_bytes(b"partial")
    (root / ".DS_Store").write_bytes(b"junk")
    assert ed.data_digest(root) == changed
    (root / "manifest.json").write_text('{"minute": {"x": 1}}')
    assert ed.data_digest(root) != changed
    (root / "manifest.json").unlink()
    assert ed.data_digest(root) is None
