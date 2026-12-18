"""Replications run the primary's engine from a pinned worktree (contract v1.4)."""
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backtest import experiment_runner as er
from backtest.experiment_catalog import build_catalog

ET = er.ET
NIGHT = datetime(2026, 12, 16, 20, 5, tzinfo=ET)

CHILD = '''
import argparse, json, sys
p = argparse.ArgumentParser()
p.add_argument("cmd"); p.add_argument("--request"); p.add_argument("--out")
a = p.parse_args()
req = json.load(open(a.request))
mode = open("MODE").read().strip()
if mode == "fail":
    json.dump({"ok": False, "error": "boom in pinned tree"}, open(a.out, "w"))
    sys.exit(1)
json.dump({"ok": True, "engine_ref": req["engine_ref"], "engine_digest": "b" * 64,
           "catalog_version": "cv", "baseline_config_hash": "h1",
           "variant_config_hash": "h2", "baseline_digest": "bd", "arms": {"cwd": __file__},
           "notes": ["child"]}, open(a.out, "w"))
'''


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    (r / "backtest").mkdir(parents=True)
    _git(r, "init", "-q")
    (r / "backtest" / "__init__.py").write_text("")
    (r / "backtest" / "cli.py").write_text(CHILD)
    (r / "MODE").write_text("ok")
    return r


def _main(repo: Path, sha: str) -> None:
    _git(repo, "update-ref", "refs/remotes/origin/main", sha)


def test_worktree_created_reused_and_reset(repo: Path, tmp_path: Path) -> None:
    sha = _commit(repo, "c1")
    (repo / "x.txt").write_text("later")
    head = _commit(repo, "c2")
    _main(repo, head)
    state = tmp_path / "state"
    tree = er.ensure_pinned_worktree(sha, repo=repo, state_dir=state)
    assert tree == state / "pinned" / sha
    assert _git(tree, "rev-parse", "HEAD") == sha and not (tree / "x.txt").exists()
    (tree / "MODE").write_text("dirty")
    (tree / "junk.py").write_text("x")
    assert er.ensure_pinned_worktree(sha, repo=repo, state_dir=state) == tree
    assert (tree / "MODE").read_text() == "ok" and not (tree / "junk.py").exists()
    assert (state / "pinned" / f"{sha}.last-used").exists()


def test_pin_must_be_an_ancestor_of_origin_main(repo: Path, tmp_path: Path) -> None:
    base = _commit(repo, "c1")
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "y.txt").write_text("side")
    side = _commit(repo, "side")
    _main(repo, base)
    with pytest.raises(er.PinError, match="not an ancestor"):
        er.ensure_pinned_worktree(side, repo=repo, state_dir=tmp_path / "s")
    with pytest.raises(er.PinError, match="unknown engine_ref"):
        er.ensure_pinned_worktree("f" * 40, repo=repo, state_dir=tmp_path / "s")
    with pytest.raises(er.PinError):
        er.ensure_pinned_worktree("main", repo=repo, state_dir=tmp_path / "s")


def test_prune_removes_only_old_unkept_worktrees(repo: Path, tmp_path: Path) -> None:
    a = _commit(repo, "a")
    (repo / "b.txt").write_text("b")
    b = _commit(repo, "b")
    (repo / "c.txt").write_text("c")
    c = _commit(repo, "c")
    _main(repo, c)
    state = tmp_path / "state"
    for sha in (a, b, c):
        er.ensure_pinned_worktree(sha, repo=repo, state_dir=state)
    old = time.time() - 31 * 86400
    for sha in (a, b):
        os.utime(state / "pinned" / f"{sha}.last-used", (old, old))
    removed = er.prune_pinned_worktrees(repo=repo, state_dir=state, keep=frozenset({b}))
    assert removed == [a]
    assert not (state / "pinned" / a).exists() and (state / "pinned" / b).exists()
    assert (state / "pinned" / c).exists()


def _claim(sha: str | None, **pinned: Any) -> er.Claim:
    payload: dict[str, Any] = {"claim_id": "clm", "experiment": {"experiment_id": "exp-1"},
                               "phase": "replication"}
    if sha is not None:
        payload["pinned"] = {"engine_ref": sha, **pinned}
    return er.Claim(experiment_id="exp-1", claim_id="clm", phase="replication",
                    start=date(2022, 1, 3), end=date(2022, 1, 7),
                    in_sample_end=date(2022, 1, 5), oos_start=date(2022, 1, 6),
                    overrides={"top_n": 3}, catalog_version="cv", raw=payload)


def test_claim_pin_fields_and_fallback() -> None:
    sha = "a" * 40
    pin = er.claim_pin(_claim(sha, engine_digest="d" * 64, baseline_digest="bd"))
    assert pin == er.Pin(sha, "d" * 64, "bd")
    c = _claim(None)
    c.raw["experiment"]["evaluation_plan"] = {"primary_engine_ref": sha,
                                              "primary_engine_digest": "e" * 64}
    assert er.claim_pin(c) == er.Pin(sha, "e" * 64, None)
    with pytest.raises(er.PinError):
        er.claim_pin(_claim(None))


def test_run_pinned_arms_executes_the_pinned_tree(repo: Path, tmp_path: Path) -> None:
    sha = _commit(repo, "c1")
    (repo / "MODE").write_text("fail")
    head = _commit(repo, "c2")  # origin/main moved on; the pinned tree still says "ok"
    _main(repo, head)
    state, runs = tmp_path / "state", tmp_path / "runs"
    deadline = datetime.now(ET) + timedelta(hours=1)
    part = er.run_pinned_arms(_claim(sha, engine_digest="b" * 64, baseline_digest="other"),
                              runs, deadline, repo=repo, state_dir=state)
    assert part["engine_ref"] == sha and part["engine_digest"] == "b" * 64
    assert part["arms"]["cwd"].startswith(str((state / "pinned" / sha).resolve()))
    assert any(sha in n for n in part["notes"])
    assert not any("engine_digest differs" in n for n in part["notes"])
    assert any("baseline_digest differs" in n for n in part["notes"])
    req = json.loads((runs / "exp-1" / "replication" / er.ARM_REQUEST).read_text())
    assert req["engine_ref"] == sha and req["overrides"] == {"top_n": 3}
    # the primary's digest differs (env/data drift): reported, not hidden
    part = er.run_pinned_arms(_claim(sha, engine_digest="c" * 64), runs, deadline,
                              repo=repo, state_dir=state)
    assert any("engine_digest differs" in n for n in part["notes"])
    # the HEAD commit's child fails → error propagated with the child's message
    with pytest.raises(RuntimeError, match="boom in pinned tree"):
        er.run_pinned_arms(_claim(head), runs, deadline, repo=repo, state_dir=state)


def test_replication_without_pin_posts_runner_failure(tmp_path: Path) -> None:
    import httpx
    calls: list[tuple[str, Any]] = []
    cat = build_catalog()
    claim = {"claim_id": "clm-1", "phase": "replication",
             "experiment": {"experiment_id": "exp-1"},
             "window": {"start": "2022-01-03", "end": "2022-01-07"},
             "catalog_version": cat["catalog_version"],
             "variant": {"overrides": {"top_n": 3}}}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path.endswith("/claim"):
            return httpx.Response(200, json=claim)
        return httpx.Response(200, json={})

    client = er.AltAgiClient("http://agi", "t", transport=httpx.MockTransport(handler))
    deps = er.RunnerDeps(engine=lambda *a, **k: [], now=lambda: NIGHT,
                         engine_ref=lambda: "0" * 40, data_digest=lambda: None,
                         engine_digest=lambda d: "e" * 64,
                         is_trading_day=lambda d: d.weekday() < 5)
    assert er.run_once(client, runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                       deps=deps) == 1
    fail = [b for p, b in calls if p.endswith("runner-failure")]
    assert fail and "PinError" in fail[0]["error"]
    assert not any(p.endswith("runner-result") for p, _ in calls)


def test_run_arm_request_refuses_foreign_tree(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    req = tmp_path / "req.json"
    req.write_text(json.dumps({"engine_ref": "a" * 40}))
    monkeypatch.chdir(tmp_path)
    assert er.run_arm_request(req, tmp_path / "out.json") == 1
    out = json.loads((tmp_path / "out.json").read_text())
    assert out["ok"] is False and "not the pinned tree" in out["error"]


def test_run_arm_request_computes_arms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "a" * 40
    monkeypatch.chdir(er.REPO_ROOT)
    for mod in (er.pinned, er.runner):        # the modules that call _tree_at
        monkeypatch.setattr(mod, "_tree_at", lambda tree, s: s == sha)
    cat = build_catalog(engine_ref=sha)
    req = tmp_path / "req.json"
    req.write_text(json.dumps({
        "experiment_id": "exp-1", "claim_id": "clm", "phase": "replication",
        "start": "2022-01-03", "end": "2022-01-07", "in_sample_end": "2022-01-05",
        "oos_start": "2022-01-06", "overrides": {"rvol_min": 2.0},
        "catalog_version": cat["catalog_version"],
        "deadline": er.next_deadline(NIGHT).isoformat(), "runs_dir": str(tmp_path / "runs"),
        "engine_ref": sha, "account_equity": "87654.32",
        "equity_note": "account equity 87654.32 pinned (test)"}))

    def engine(config: Any, out_dir: Path, candidate_fn: Any = None) -> list[Any]:
        return [SimpleNamespace(date="2022-01-03", equity_start=100000, equity_end=100000,
                                trades=[])]

    deps = er.RunnerDeps(engine=engine, base_candidates=lambda d, p: [], now=lambda: NIGHT,
                         minute_symbols=None, data_digest=lambda: None,
                         engine_digest=lambda d: "e" * 64,
                         is_trading_day=lambda d: d.weekday() < 5)
    assert er.run_arm_request(req, tmp_path / "out.json", deps) == 0
    out = json.loads((tmp_path / "out.json").read_text())
    assert out["ok"] and out["engine_ref"] == sha and out["engine_digest"] == "e" * 64
    assert set(er.PART_KEYS) <= set(out)
    assert len(out["arms"]["baseline"]["full"]["daily"]) == 5
    assert "account equity 87654.32 pinned (test)" in out["notes"]
    # the experiment-arm subprocess detects its own engine's ambiguity support (v1.5)
    from backtest.experiment_catalog import corner_set  # noqa: PLC0415
    corners = corner_set({"rvol_min": 2.0})
    if corners:
        assert set(out["modes"]) == {c.name for c in corners}
        assert out["modes"][corners[0].name] == out["arms"]
    else:
        assert "modes" not in out
