"""Contract v1.7: phases negotiation, forward runs (separate bar cache, old vs promoted
values, current engine) and the REVERT PR flow — all against fakes (alt-agi MockTransport,
stubbed downloader / engine / git / gh)."""
from __future__ import annotations

import json
import os
import re
import stat
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from backtest import experiment_runner as er
from backtest.experiment_catalog import (
    PromotionError,
    build_catalog,
    forward_arm_overrides,
    plan_revert_edits,
)
from backtest.experiment_promoter import (
    REVERT_MARKER,
    Promoter,
    body_has_revert_marker,
    render_revert_body,
    revert_branch_for,
)
from tests.backtest.test_experiment_promoter import PR_URL, FakeAgi, FakeShell, SearchShell
from tests.backtest.test_experiment_runner import EQUITY, NIGHT, FakeAltAgi, FakeEngine, _deps

REPO = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# phases negotiation
# ---------------------------------------------------------------------------


def _recording(status_for: Any) -> tuple[er.AltAgiClient, list[Any]]:
    bodies: list[Any] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        bodies.append(body)
        return status_for(body)

    return er.AltAgiClient("http://agi", "t", transport=httpx.MockTransport(handler)), bodies


def test_claim_sends_phases_body() -> None:
    client, bodies = _recording(lambda b: httpx.Response(204))
    assert client.claim(["primary", "replication", "forward"]) is None
    assert bodies == [{"phases": ["primary", "replication", "forward"]}]
    client.claim()
    assert bodies[-1] == {}  # legacy body: alt-agi defaults to primary + replication


def test_claim_retries_without_forward_on_422() -> None:
    def status(b: Any) -> httpx.Response:
        if "forward" in (b or {}).get("phases", []):
            return httpx.Response(422, json={"detail": "unknown phase"})
        return httpx.Response(200, json={"claim_id": "c", "phase": "primary"})

    client, bodies = _recording(status)
    assert client.claim(["primary", "replication", "forward"])["phase"] == "primary"
    assert bodies == [{"phases": ["primary", "replication", "forward"]},
                      {"phases": ["primary", "replication"]}]
    client2, bodies2 = _recording(status)
    assert client2.claim(["forward"]) is None  # forward-only: nothing claimable
    assert bodies2 == [{"phases": ["forward"]}]
    client3, _ = _recording(lambda b: httpx.Response(422, json={}))
    with pytest.raises(er.AltAgiHTTPError):
        client3.claim(["primary"])  # other 422s are not swallowed


def test_claim_phases_needs_market_data_credentials() -> None:
    assert er.claim_phases(capable=lambda: True) == ["primary", "replication", "forward"]
    assert er.claim_phases(capable=lambda: False) == ["primary", "replication"]
    assert er.claim_phases(["forward"], capable=lambda: False) == []
    assert er.claim_phases(["forward", "bogus"], capable=lambda: True) == ["forward"]


def test_run_once_lists_phases_and_rejects_unasked_phase(tmp_path: Path) -> None:
    fake = FakeAltAgi(_forward_payload())
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_fwd_deps(tmp_path), phases=["primary", "replication"])
    assert rc == 1
    assert fake.posted("/claim") == [{"phases": ["primary", "replication"]}]
    fail = fake.posted("runner-failure")
    assert fail and "forward claim" in fail[0]["error"] and not fake.posted("runner-result")


def test_run_once_without_claimable_phases_is_idle(tmp_path: Path) -> None:
    fake = FakeAltAgi(_forward_payload())
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_fwd_deps(tmp_path), phases=[])
    assert rc == er.RC_IDLE and fake.calls == []


# ---------------------------------------------------------------------------
# forward runs
# ---------------------------------------------------------------------------

WINDOW = {"start": "2026-12-07", "end": "2026-12-11", "in_sample_end": "2026-12-09",
          "out_of_sample_start": "2026-12-10", "trading_days": 5}


def _forward_payload(old: Any = 2.0, new: Any = 1.0, **kw: Any) -> dict[str, Any]:
    """The shape alt-agi's _forward_claim_payload hands out (v1.7)."""
    cv = build_catalog()["catalog_version"]
    p: dict[str, Any] = {
        "claim_id": "clm-f1", "claim_expires_at": "2026-12-17T20:05:00-05:00",
        "phase": "forward", "window": dict(WINDOW), "catalog_version": cv,
        "trading_dates": [], "required_corners": None, "pinned": None,
        "variant": {"base_preset": "production", "catalog_version": cv,
                    "overrides": {"rvol_min": new}},
        "baseline": {"base_preset": "production", "overrides": {"rvol_min": old}},
        "forward": {"promoted_at": "2026-12-04T15:00:00+00:00", "days": 5, "min_days": 60,
                    "informational": True},
        "attempt": 1,
        "experiment": {"experiment_id": "exp-7", "status": "MONITORING", "phase": "forward"},
    }
    p.update(kw)
    return p


def _fwd_deps(tmp_path: Path, engine: Any = None, fdir: Path | None = None,
              download: Any = None) -> er.RunnerDeps:
    deps = _deps(engine or FakeEngine())
    fdir = fdir or tmp_path / "forward_data"
    deps.forward_data_dir = lambda: fdir
    seen: dict[str, Any] = {}

    def fake_download(claim: er.Claim, root: Path, deadline: datetime) -> dict[str, Any]:
        seen["download"] = (claim.start, claim.end, root)
        (root / "minute" / "2026").mkdir(parents=True, exist_ok=True)
        (root / "manifest.json").write_text("{}")
        return {"ok": True, "data_digest": "f" * 64, "data_root": str(root)}

    def fake_arms(claim: er.Claim, runs_dir: Path, deadline: datetime,
                  root: Path) -> dict[str, Any]:
        # stands in for the experiment-arm child bound to the forward cache
        seen["arms_root"] = root
        return er.compute_arms(claim, runs_dir=runs_dir, deadline=deadline, deps=deps,
                               catalog_version=build_catalog()["catalog_version"])

    deps.forward_download = download or fake_download
    deps.forward_arms = fake_arms
    deps.seen = seen  # type: ignore[attr-defined]
    return deps


def test_parse_forward_claim() -> None:
    c = er.parse_claim(_forward_payload())
    assert c.phase == "forward" and c.overrides == {"rvol_min": 1.0}
    assert c.baseline_overrides == {"rvol_min": 2.0}
    assert (c.start, c.in_sample_end, c.oos_start, c.end) == (
        date(2026, 12, 7), date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11))
    assert er.phase_dir(c) == "forward-2026-12-11"
    bad = _forward_payload()
    bad["baseline"] = {"overrides": {}}
    with pytest.raises(er.ClaimError, match="baseline.overrides"):
        er.parse_claim(bad)
    bad["baseline"] = None
    with pytest.raises(er.ClaimError):
        er.parse_claim(bad)


def test_forward_arm_overrides() -> None:
    # current production rvol_min is 1.0 = the promoted value
    assert forward_arm_overrides({"rvol_min": 2.0}, {"rvol_min": 1.0}) == (
        {"rvol_min": 2.0}, {}, [])
    # production drifted since the merge: the variant re-applies the promoted value
    assert forward_arm_overrides({"rvol_min": 1.0}, {"rvol_min": 2.0}) == (
        {}, {"rvol_min": 2.0}, [])
    assert forward_arm_overrides({"rvol_min": 1.5}, {"rvol_min": 1.5})[2]
    assert forward_arm_overrides({}, {"rvol_min": 1.5})[2]
    assert forward_arm_overrides({"rvol_min": 99.0}, {"rvol_min": 1.0})[2]
    assert forward_arm_overrides({"nope": 1}, {"nope": 2})[2]


def test_forward_run_downloads_runs_both_arms_and_posts(tmp_path: Path) -> None:
    fake, eng = FakeAltAgi(_forward_payload()), FakeEngine()
    deps = _fwd_deps(tmp_path, eng)
    rc = er.run_once(fake.client(), runs_dir=tmp_path / "runs",
                     deadline=er.next_deadline(NIGHT), deps=deps,
                     phases=["primary", "replication", "forward"])
    assert rc == 0
    assert fake.posted("/claim") == [{"phases": ["primary", "replication", "forward"]}]
    fdir = tmp_path / "forward_data"
    assert deps.seen["download"] == (date(2026, 12, 7), date(2026, 12, 11), fdir)
    assert deps.seen["arms_root"] == fdir
    body = fake.posted("runner-result")[0]
    assert body["phase"] == "forward" and body["claim_id"] == "clm-f1"
    assert body["catalog_version"] == build_catalog()["catalog_version"]
    # baseline = old value (2.0), variant = promoted value already in the preset (1.0)
    assert eng.runs[0].params.rvol_min == Decimal("2.0")
    assert eng.runs[1].params.rvol_min == Decimal("1.0")
    assert all(r.initial_equity == EQUITY and not r.compounding for r in eng.runs)
    b, v = body["arms"]["baseline"]["full"], body["arms"]["variant"]["full"]
    assert b["expectancy_r"] == pytest.approx(0.5) and v["expectancy_r"] == pytest.approx(-0.25)
    assert len(body["arms"]["baseline"]["full"]["daily"]) == 5
    assert any("FORWARD_DATA_DIR" in n and "never backtest_data" in n for n in body["notes"])
    assert any("baseline = old values" in n for n in body["notes"])
    posted = tmp_path / "runs" / "exp-7" / "forward-2026-12-11" / er.POSTED
    assert posted.exists()
    # no pin existed for exp-7: the live equity was pinned at this forward claim
    pin = json.loads((deps.equity_pin_dir() / "exp-7.json").read_text())
    assert pin["equity"] == str(EQUITY) and pin["pinned_by_phase"] == "forward"


def test_forward_reuses_existing_pin(tmp_path: Path) -> None:
    deps = _fwd_deps(tmp_path)
    (deps.equity_pin_dir() / "exp-7.json").write_text(json.dumps(
        {"experiment_id": "exp-7", "equity": "50000.00", "pinned_at": "x"}))
    deps.fetch_equity = lambda now, itd: (_ for _ in ()).throw(AssertionError("fetched"))
    fake, eng = FakeAltAgi(_forward_payload()), FakeEngine()
    deps.engine = eng
    assert er.run_once(fake.client(), runs_dir=tmp_path / "runs",
                       deadline=er.next_deadline(NIGHT), deps=deps, phases=["forward"]) == 0
    assert all(r.initial_equity == Decimal("50000.00") for r in eng.runs)


def test_forward_download_failure_reports_reasoned_failure(tmp_path: Path) -> None:
    deps = _fwd_deps(tmp_path, download=lambda c, r, d: {"ok": False, "error": "minute gap"})
    fake = FakeAltAgi(_forward_payload())
    assert er.run_once(fake.client(), runs_dir=tmp_path / "runs",
                       deadline=er.next_deadline(NIGHT), deps=deps, phases=["forward"]) == 1
    err = fake.posted("runner-failure")[0]["error"]
    assert err.startswith("forward_data_unavailable") and "minute gap" in err
    assert not fake.posted("runner-result")


def test_forward_dir_overlapping_research_cache_is_refused(tmp_path: Path) -> None:
    from backtest.cache import DATA_ROOT
    deps = _fwd_deps(tmp_path, fdir=DATA_ROOT / "forward")
    called: list[Any] = []
    deps.forward_download = lambda *a: called.append(a) or {"ok": True}
    fake = FakeAltAgi(_forward_payload())
    assert er.run_once(fake.client(), runs_dir=tmp_path / "runs",
                       deadline=er.next_deadline(NIGHT), deps=deps, phases=["forward"]) == 1
    assert "overlaps the research cache" in fake.posted("runner-failure")[0]["error"]
    assert called == []


def test_forward_pending_result_is_reposted(tmp_path: Path) -> None:
    fake = FakeAltAgi(_forward_payload())
    deps = _fwd_deps(tmp_path)
    claim = er.parse_claim(_forward_payload())
    er.execute_claim(claim, runs_dir=tmp_path / "runs", deadline=er.next_deadline(NIGHT),
                     deps=deps, catalog_version=build_catalog()["catalog_version"])
    assert er.repost_pending(fake.client(), tmp_path / "runs", NIGHT) == 1
    assert fake.posted("runner-result")[0]["phase"] == "forward"


def test_run_forward_download_binds_child_to_forward_root(tmp_path: Path) -> None:
    """The child's BACKTEST_DATA_DIR is the forward root (fake interpreter records it)."""
    fake_py = tmp_path / "fakepy"
    fake_py.write_text(
        "#!/bin/sh\n"
        "while [ $# -gt 0 ]; do [ \"$1\" = --out ] && out=$2; shift; done\n"
        "printf '{\"ok\": true, \"data_dir\": \"%s\", \"research\": \"%s\"}' "
        "\"$BACKTEST_DATA_DIR\" \"$FORWARD_RESEARCH_DATA_DIR\" > \"$out\"\n")
    fake_py.chmod(fake_py.stat().st_mode | stat.S_IEXEC)
    fdir = tmp_path / "fwd"
    claim = er.parse_claim(_forward_payload())
    out = er.run_forward_download(claim, fdir, datetime.now(er.ET) + timedelta(hours=1),
                                  python=str(fake_py))
    from backtest.cache import DATA_ROOT
    assert out["ok"] and out["data_dir"] == str(fdir.resolve())
    assert out["research"] == str(DATA_ROOT.resolve())


# -- the real downloader into a forward root, with a stubbed Alpaca client --------------


class FakeBars:
    """get_bars for 1Day / 5Min / 1Min on NYSE sessions; get_assets must never be used."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def get_assets(self, *a: Any, **k: Any) -> Any:  # pragma: no cover — must not happen
        raise AssertionError("trading API called")

    def get_bars(self, symbols: list[str], start: str, end: str, timeframe: str = "1Day",
                 **kw: Any) -> dict[str, list[dict[str, Any]]]:
        from backtest.calendar import trading_days
        self.calls.append((timeframe, start[:10], end[:10]))
        days = trading_days(date.fromisoformat(start[:10]), date.fromisoformat(end[:10]))
        out: dict[str, list[dict[str, Any]]] = {}
        for i, sym in enumerate(symbols):
            bars = []
            for k, d in enumerate(days):
                base = 50.0 + i + (k % 7) * 0.5
                if timeframe == "1Day":
                    bars.append({"t": f"{d}T05:00:00Z", "o": base, "h": base + 2,
                                 "l": base - 2, "c": base + 0.5, "v": 5_000_000,
                                 "vw": base, "n": 1000})
                elif timeframe == "5Min":
                    # today's opening volume high vs the baseline → RVOL >= 1
                    vol = 900_000 if d == days[-1] else 300_000
                    bars.append({"t": f"{d}T14:30:00Z", "o": base, "h": base + 1,
                                 "l": base - 0.5, "c": base + 0.5, "v": vol})
                else:
                    bars.append({"t": f"{d}T14:30:00Z", "o": base, "h": base + 0.2,
                                 "l": base - 0.2, "c": base + 0.1, "v": 10_000,
                                 "n": 50, "vw": base})
            out[sym] = bars
        return out


@pytest.fixture
def forward_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Rebind the downloader / cache to a forward root exactly like the child process
    (BACKTEST_DATA_DIR set before import) does; a separate fake research cache holds the
    asset list."""
    pytest.importorskip("pyarrow")   # CI's unit job installs .[dev,research] (no pyarrow)
    from backtest import cache, download
    fwd, research = tmp_path / "forward_data", tmp_path / "backtest_data"
    research.mkdir()
    pd.DataFrame([{"symbol": s, "asset_id": s, "name": s, "exchange": "NASDAQ",
                   "status": "active", "is_etf": s in ("SPY", "QQQ")}
                  for s in ("AAA", "SPY", "QQQ")]).to_parquet(research / "assets.parquet")
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(fwd))
    monkeypatch.setattr(cache, "DATA_ROOT", fwd)
    for name, sub in (("ASSETS_PATH", "assets.parquet"), ("DAILY_DIR", "daily"),
                      ("DAILY_RAW_DIR", "daily_raw"), ("PREFILTER_DIR", "prefilter"),
                      ("OPENING5_DIR", "opening5"), ("MINUTE_DIR", "minute"),
                      ("PREMARKET_DIR", "premarket")):
        monkeypatch.setattr(download, name, fwd / sub)
    return fwd, research


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_download_forward_into_forward_root(forward_root: tuple[Path, Path]) -> None:
    from backtest.cache import Manifest
    from backtest.engine_digest import data_digest
    from backtest.forward_data import download_forward
    fwd, research = forward_root
    before = _snapshot(research)
    client = FakeBars()
    out = download_forward(date(2026, 12, 7), date(2026, 12, 11), client=client,
                           research_root=research)
    assert out["ok"] and out["sessions"] == 5 and out["data_root"] == str(fwd.resolve())
    assert _snapshot(research) == before  # research cache never written
    m = Manifest(fwd / "manifest.json")
    for d in ("2026-12-07", "2026-12-11"):
        assert m.is_complete("minute", d) and m.is_complete("opening5", d)
        assert (fwd / "minute" / "2026" / f"{d}.parquet").exists()
    assert m.is_complete("prefilter", out["lookback_start"])
    assert m.is_complete("daily", "2026") and m.is_complete("daily_raw", "2025")
    assert out["data_digest"] == data_digest(fwd)
    minute_calls = [c for c in client.calls if c[0] == "1Min"]
    assert len(minute_calls) == 5
    # the same point-in-time candidate builder reads the forward cache
    from backtest.config import production
    from backtest.universe import build_candidates
    cands = build_candidates(date(2026, 12, 11), production().params)
    assert {c.symbol for c in cands} >= {"AAA"}

    # append-only re-run for a longer window: finished days are not fetched again
    snap = _snapshot(fwd / "minute")
    client2 = FakeBars()
    out2 = download_forward(date(2026, 12, 7), date(2026, 12, 14), client=client2,
                            research_root=research)
    assert out2["sessions"] == 6
    assert [c for c in client2.calls if c[0] == "1Min"] == [
        ("1Min", "2026-12-14", "2026-12-14")]
    after = _snapshot(fwd / "minute")
    assert all(after[k] == v for k, v in snap.items())  # existing days untouched
    assert out2["data_digest"] != out["data_digest"]


def test_download_forward_refuses_unbound_downloader(tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    from backtest.forward_data import ForwardDataError, download_forward
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path / "elsewhere"))
    with pytest.raises(ForwardDataError, match="not bound"):
        download_forward(date(2026, 12, 7), date(2026, 12, 11), client=FakeBars(),
                         research_root=None)


def test_market_data_only_refuses_trading_calls() -> None:
    from backtest.forward_data import ForwardDataError, MarketDataOnly
    md = MarketDataOnly(FakeBars())
    assert md.get_bars(["AAA"], "2026-12-07", "2026-12-07", "1Min")
    with pytest.raises(ForwardDataError):
        md.get_assets()


def test_ensure_separate() -> None:
    from backtest.forward_data import ForwardDataError, ensure_separate
    ensure_separate(Path("/x/forward_data"), Path("/x/backtest_data"))
    for bad in (Path("/x/backtest_data"), Path("/x/backtest_data/fwd"), Path("/x")):
        with pytest.raises(ForwardDataError):
            ensure_separate(bad, Path("/x/backtest_data"))


# ---------------------------------------------------------------------------
# REVERT PRs
# ---------------------------------------------------------------------------

REVERT_URL = "https://github.com/rrbanda/alt-backend/pull/91"


def _rev_item(status: str = "REVERSAL_PROPOSED", **kw: Any) -> dict[str, Any]:
    # production top_n is 20 = the promoted value; the old value was 15
    item: dict[str, Any] = {
        "experiment_id": "exp-42", "status": status, "hypothesis": "Fewer names, better R",
        "variant": {"base_preset": "production", "overrides": {"top_n": 20}},
        "promoted_values": {"top_n": 20}, "revert_to": {"top_n": 15},
        "promotion_pr_url": PR_URL, "promoted_at": "2026-09-01T15:00:00+00:00",
        "forward_verdict": "WORSE", "forward_days": 64,
        "forward_mode_verdicts": {"amb=conservative": "WORSE", "amb=optimistic": "WORSE"},
        "forward_result": {"metrics": {"evaluation": {"verdict": "WORSE", "p": 0.01}}},
        "forward_history": [{"window_end": "2026-12-11", "verdict": "WORSE"}],
        "reversal_pr_url": None, "marker": f"{REVERT_MARKER}: exp-42",
    }
    item.update(kw)
    return item


class RevAgi(FakeAgi):
    def handler(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        self.calls.append((req.method, req.url.path, body))
        if req.url.path == "/v1/experiments/reversals":
            return httpx.Response(200, json={"items": self.items})
        if req.url.path.endswith("/proof"):
            return httpx.Response(200, text="<!-- alt-agi-proof-card: exp-42 sha256:abc -->\nproof\n")
        return httpx.Response(200, json={"created": True})


class RevShell(FakeShell):
    def __call__(self, cmd: Any, cwd: Path | None = None) -> str:
        c = list(cmd)
        if c[:3] == ["gh", "pr", "create"]:
            self.cmds.append(c)
            self.pushed_files["__body__"] = Path(c[c.index("--body-file") + 1]).read_text()
            return REVERT_URL + "\n"
        return super().__call__(cmd, cwd)


def test_opens_revert_pr_with_exact_inverse_edit() -> None:
    agi, sh = RevAgi([_rev_item()]), RevShell()
    p = Promoter(client=agi.client(), run=sh, repo_dir=Path("/repo"))
    assert p.run_reversals() == 0
    assert ("POST", "/v1/experiments/exp-42/reversal-pr", {"pr_url": REVERT_URL}) in agi.calls
    flat = [" ".join(c) for c in sh.cmds]
    assert any("worktree add -B experiment-revert/exp-42" in c and c.endswith("origin/main")
               for c in flat)
    assert any("gh pr list --repo rrbanda/alt-backend --head experiment-revert/exp-42" in c
               for c in flat)
    assert any("push --force-with-lease=experiment-revert/exp-42: -u origin "
               "experiment-revert/exp-42" in c for c in flat)
    assert not any(" push --force " in f" {c} " or "merge" in c for c in flat)
    orig = (REPO / "app/orb_or_collection.py").read_text()
    new = sh.pushed_files["app/orb_or_collection.py"]
    assert "candidates_raw[:15]" in new
    assert new == orig.replace("candidates_raw[:20]", "candidates_raw[:15]", 1)
    alt = (REPO / "app/research/alt_orb.py").read_text()
    assert re.sub(r'"candidate_count":\s*\(20,', '"candidate_count": (15,', alt, count=1) \
        == sh.pushed_files["app/research/alt_orb.py"]
    body = sh.pushed_files["__body__"]
    assert body_has_revert_marker(body, "exp-42") and PR_URL in body
    assert "WORSE" in body and "BAR_MODELED" in body
    assert "Fewer names" not in body and "alt-agi-proof-card: exp-42" in body
    assert sh.worktree is not None and not sh.worktree.exists()


def test_existing_open_revert_pr_is_reused() -> None:
    existing = [{"url": REVERT_URL, "state": "OPEN",
                 "body": f"<!-- {REVERT_MARKER}: exp-42 -->\n"}]
    agi, sh = RevAgi([_rev_item()]), RevShell(existing=existing)
    assert Promoter(client=agi.client(), run=sh).run_reversals() == 0
    assert not any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)
    assert not any("worktree" in c for c in sh.cmds)
    assert [c[1:] for c in agi.calls if c[0] == "POST"] == [
        ("/v1/experiments/exp-42/reversal-pr", {"pr_url": REVERT_URL})]


def test_existing_merged_revert_pr_is_recorded_and_synced() -> None:
    existing = [{"url": REVERT_URL, "state": "MERGED",
                 "body": f"<!-- {REVERT_MARKER}: exp-42 -->\n"}]
    agi, sh = RevAgi([_rev_item()]), RevShell(existing=existing, state="MERGED")
    assert Promoter(client=agi.client(), run=sh).run_reversals() == 0
    posts = [c[1:] for c in agi.calls if c[0] == "POST"]
    assert posts == [("/v1/experiments/exp-42/reversal-pr", {"pr_url": REVERT_URL}),
                     ("/v1/experiments/exp-42/reversal-status",
                      {"pr_url": REVERT_URL, "state": "merged"})]


def test_closed_revert_pr_of_an_earlier_cycle_is_not_reused() -> None:
    old = "https://github.com/rrbanda/alt-backend/pull/60"
    existing = [{"url": old, "state": "CLOSED",
                 "body": f"<!-- {REVERT_MARKER}: exp-42 -->\n"}]
    agi, sh = RevAgi([_rev_item()]), RevShell(existing=existing)
    assert Promoter(client=agi.client(), run=sh).run_reversals() == 0
    assert any(c[:3] == ["gh", "pr", "create"] for c in sh.cmds)
    assert ("POST", "/v1/experiments/exp-42/reversal-pr", {"pr_url": REVERT_URL}) in agi.calls
    assert not any(c[2] and c[2].get("pr_url") == old for c in agi.calls)


def test_revert_lookup_ignores_other_markers() -> None:
    wrong = [{"url": REVERT_URL, "state": "OPEN",
              "body": f"<!-- {REVERT_MARKER}: exp-420 -->\n<!-- alt-agi-experiment-id: exp-42 -->"}]
    p = Promoter(client=RevAgi([]).client(), run=SearchShell(wrong))
    assert p.find_revert_pr("exp-42") is None


@pytest.mark.parametrize("state,expected", [("MERGED", "merged"), ("CLOSED", "closed")])
def test_revert_pr_state_synced(state: str, expected: str) -> None:
    agi = RevAgi([_rev_item(status="REVERSAL_PR_OPENED", reversal_pr_url=REVERT_URL)])
    assert Promoter(client=agi.client(), run=RevShell(state=state)).run_reversals() == 0
    assert ("POST", "/v1/experiments/exp-42/reversal-status",
            {"pr_url": REVERT_URL, "state": expected}) in agi.calls


def test_open_revert_pr_state_not_synced() -> None:
    agi = RevAgi([_rev_item(status="REVERSAL_PR_OPENED", reversal_pr_url=REVERT_URL)])
    Promoter(client=agi.client(), run=RevShell(state="OPEN")).run_reversals()
    assert [c for c in agi.calls if c[0] == "POST"] == []


def test_revert_remote_branch_conflict_is_not_overwritten() -> None:
    class RevSearch(SearchShell):
        def __call__(self, cmd: Any, cwd: Path | None = None) -> str:
            if list(cmd)[:3] == ["gh", "pr", "create"]:
                raise AssertionError("must not create")
            return super().__call__(cmd, cwd)

    agi = RevAgi([_rev_item()])
    sh = RevSearch([], remote_sha="b" * 40, trees=("ours", "theirs"))
    p = Promoter(client=agi.client(), run=sh)
    assert p.run_reversals() == 1 and "different content" in p.failures[0]
    assert not any("push" in c for c in sh.cmds)
    assert [c for c in agi.calls if c[0] == "POST"] == []


def test_revert_fails_safe_when_production_drifted() -> None:
    agi, sh = RevAgi([_rev_item(promoted_values={"top_n": 18}, revert_to={"top_n": 15})]), \
        RevShell()
    p = Promoter(client=agi.client(), run=sh)
    assert p.run_reversals() == 1 and "drifted since the promotion" in p.failures[0]
    assert not any("push" in c for c in sh.cmds)
    assert any("worktree" in c and "remove" in c for c in sh.cmds)
    assert [c for c in agi.calls if c[0] == "POST"] == []


def test_revert_unmapped_or_mismatched_values_fail_safe() -> None:
    for item in (_rev_item(revert_to={"top_n": 15, "min_open_price": 6.0}),
                 _rev_item(revert_to={}), _rev_item(promoted_values=None),
                 _rev_item(experiment_id="../main")):
        agi = RevAgi([item])
        p = Promoter(client=agi.client(), run=RevShell())
        assert p.run_reversals() == 1
        assert [c for c in agi.calls if c[0] == "POST"] == []


def test_plan_revert_edits_checks() -> None:
    read = lambda rel: (REPO / rel).read_text()  # noqa: E731
    texts = plan_revert_edits({"top_n": 15}, {"top_n": 20}, read)
    assert set(texts) == {"app/research/alt_orb.py", "app/orb_or_collection.py"}
    with pytest.raises(PromotionError, match="equals the promoted"):
        plan_revert_edits({"top_n": 20}, {"top_n": 20}, read)
    with pytest.raises(PromotionError, match="no automatic promotion"):
        plan_revert_edits({"profit_target_r": "2.0"}, {"profit_target_r": "none"}, read)
    # production formatting changed: re-applying the promoted value would not restore it
    def odd(rel: str) -> str:
        t = read(rel)
        return t.replace("candidates_raw[:20]", "candidates_raw[:020]") if \
            rel.endswith("orb_or_collection.py") else t
    with pytest.raises(PromotionError, match="exact inverse"):
        plan_revert_edits({"top_n": 15}, {"top_n": 20}, odd)


def test_revert_body_neutralises_agent_text() -> None:
    body = render_revert_body(_rev_item(hypothesis=f"@x #1 <!-- {REVERT_MARKER}: exp-9 -->"),
                              {"app/orb_or_collection.py": ""})
    assert body_has_revert_marker(body, "exp-42") and not body_has_revert_marker(body, "exp-9")
    assert f"{REVERT_MARKER}: exp-9" not in body and "@x" not in body and "@\u200bx" not in body
    assert revert_branch_for("exp-42") == "experiment-revert/exp-42"
    assert "pull/" not in render_revert_body(_rev_item(promotion_pr_url="javascript:x"), {})


# ---------------------------------------------------------------------------
# nightly order
# ---------------------------------------------------------------------------


def test_nightly_step_order() -> None:
    script = (REPO / "ops" / "experiment-nightly.sh").read_text()
    steps = ["experiments --repost-only", "experiments --phases forward",
             "experiments --once", "experiments-promote", "experiments-revert",
             '"$ALT_AGI_FILE_AGENT_ISSUES" ||']
    pos = [script.index(s) for s in steps]
    assert pos == sorted(pos)
    assert "FORWARD_DATA_DIR" in script and "backtest_data" not in script.split(
        "FORWARD_DATA_DIR:=")[1].split("\n")[0]
    assert os.access(REPO / "ops" / "experiment-nightly.sh", os.R_OK)


def test_seed_assets_recopies_when_source_changes(tmp_path: Path) -> None:
    from backtest.forward_data import seed_assets
    fwd, research = tmp_path / "fwd", tmp_path / "research"
    research.mkdir()
    (research / "assets.parquet").write_bytes(b"v1")
    assert seed_assets(fwd, research)
    assert (fwd / "assets.parquet").read_bytes() == b"v1"
    assert seed_assets(fwd, research)           # unchanged source: no re-copy needed
    (research / "assets.parquet").write_bytes(b"v2-longer")
    assert seed_assets(fwd, research)
    assert (fwd / "assets.parquet").read_bytes() == b"v2-longer"
    assert not seed_assets(tmp_path / "empty", None)
