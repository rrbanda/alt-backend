"""Backtest ↔ intelligence bridge: point-in-time features, variants, CLI (tiny fixtures)."""

from __future__ import annotations

import importlib.util
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from backtest.config import CostModel, RunConfig, StrategyParams
from backtest.features import (
    AltAgiFeatureSource,
    CompositeFeatureSource,
    PremarketFeatureSource,
    StaticFeatureSource,
    catalyst_features,
    point_in_time_records,
    summarize_premarket_bars,
)
from backtest.variants import (
    Variant,
    builtin_variants,
    exclude_catalyst_status,
    reconstruct_worker_universe,
    render_report,
    run_variants,
    trades_per_arm_needed,
    welch_vs,
)

ET = ZoneInfo("America/New_York")
needs_pyarrow = pytest.mark.skipif(
    importlib.util.find_spec("pyarrow") is None, reason="pyarrow not installed"
)

D = date(2024, 1, 25)  # Thursday


def _et(h: int, m: int, d: date = D) -> str:
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ET).isoformat()


# ── point-in-time feature primitives ───────────────────────────────────────


def test_premarket_summary_excludes_bars_closing_after_freeze():
    bars = [
        {"t": _et(4, 0), "c": "10.0", "v": 100},
        {"t": _et(9, 20), "c": "10.5", "v": 200},  # closes 09:25 → known at freeze
        {"t": _et(9, 25), "c": "99.0", "v": 9999},  # closes 09:30 → look-ahead
        {"t": _et(3, 55), "c": "1.0", "v": 1},  # before 04:00
    ]
    s = summarize_premarket_bars(bars, D)
    assert s == {"pm_last": "10.5", "pm_volume": 300, "pm_bars": 2}
    assert summarize_premarket_bars([], D) is None


def _rec(rec_at: str, cats: list[dict], as_of: str | None = None,
         valid_until: str = "2099-01-01T00:00:00+00:00") -> dict:
    return {"recorded_at": rec_at, "as_of": as_of or rec_at, "valid_until": valid_until,
            "typed_output": {"catalysts": cats}}


def test_point_in_time_records_and_latest_catalyst_wins():
    known = datetime(2024, 1, 25, 14, 35, tzinfo=ZoneInfo("UTC"))
    early = _rec("2024-01-25T13:00:00Z", [{"symbol": "A", "status": "UNVERIFIED"}])
    later = _rec("2024-01-25T14:00:00Z", [{"symbol": "A", "status": "CONFIRMED",
                                           "category": "EARNINGS"}])
    future = _rec("2024-01-25T15:00:00Z", [{"symbol": "A", "status": "CONFLICTING"}])
    expired = _rec("2024-01-24T13:00:00Z", [{"symbol": "B", "status": "CONFIRMED"}],
                   valid_until="2024-01-24T20:00:00Z")
    no_rec_at = {"as_of": "2024-01-25T13:00:00Z", "typed_output": {"catalysts": []}}
    kept = point_in_time_records([early, later, future, expired, no_rec_at], known)
    assert kept == [early, later]
    assert catalyst_features(kept) == {
        "A": {"catalyst_status": "CONFIRMED", "catalyst_category": "EARNINGS"}
    }


def test_alt_agi_source_known_at_param_absent_history_cache_and_errors(tmp_path: Path):
    calls: list[dict] = []
    leak = _rec("2024-01-25T18:00:00Z", [{"symbol": "A", "status": "CONFLICTING"}])
    ok = _rec("2024-01-25T13:00:00Z", [{"symbol": "A", "status": "CONFIRMED"}])

    def fetch(url, params, headers):
        calls.append(params)
        return {"items": [ok, leak]}  # a server ignoring known_at returns the future record

    src = AltAgiFeatureSource("http://agi", available_from=date(2024, 1, 2),
                              cache_dir=tmp_path, fetch=fetch)
    assert src.features_for(D, ["A", "B"]) == {"A": {"catalyst_status": "CONFIRMED",
                                                      "catalyst_category": None}}
    assert calls[0]["known_at"] == _et(9, 35)
    assert calls[0]["exclude_superseded"] == "false"
    assert (tmp_path / f"{D}.json").exists()
    # before the service existed → absent, no request
    assert src.features_for(date(2023, 12, 1), ["A"]) == {}
    assert len(calls) == 1
    # cache hit on a fresh instance → no request
    src2 = AltAgiFeatureSource("http://agi", cache_dir=tmp_path, fetch=fetch)
    src2.features_for(D, ["A"])
    assert len(calls) == 1

    def boom(*_):
        raise RuntimeError("down")

    src3 = AltAgiFeatureSource("http://agi", cache_dir=tmp_path / "x", fetch=boom)
    assert src3.features_for(D, ["A"]) == {}
    assert not (tmp_path / "x" / f"{D}.json").exists()  # transient error not frozen


def test_composite_does_not_overwrite():
    a = StaticFeatureSource({D: {"A": {"x": 1}}}, name="a")
    b = StaticFeatureSource({D: {"A": {"x": 2, "y": 3}}}, name="b")
    c = CompositeFeatureSource([a, b])
    assert c.features_for(D, ["A"]) == {"A": {"x": 1, "y": 3}}
    assert c.name == "a+b"


def test_reconstruct_worker_universe_gappers_then_dollar_adv():
    feats = {
        "GAP1": {"prior_close": 20, "adv14": 1e6, "premarket_change_pct": Decimal("0.08")},
        "GAP2": {"prior_close": 20, "adv14": 1e6, "premarket_change_pct": Decimal("0.03")},
        "SMALLGAP": {"prior_close": 20, "adv14": 1e6, "premarket_change_pct": Decimal("0.01")},
        "BIG": {"prior_close": 500, "adv14": 5e7},
        "MID": {"prior_close": 100, "adv14": 1e7},
        "PENNY": {"prior_close": 4, "adv14": 9e9, "premarket_change_pct": Decimal("0.5")},
        "SPY": {"prior_close": 500, "adv14": 9e9},
    }
    assert reconstruct_worker_universe(feats, stock_slots=3) == ["GAP1", "GAP2", "BIG",
                                                                  "SPY", "QQQ"]
    assert reconstruct_worker_universe(feats, stock_slots=28)[:5] == [
        "GAP1", "GAP2", "BIG", "MID", "SMALLGAP"]


def test_significance_math():
    assert trades_per_arm_needed(0.5) == 1570  # the ≈1,600 rule of thumb
    assert trades_per_arm_needed(1.5) == 14128
    w = welch_vs([0.0, 1.0] * 50, [0.5, 1.5] * 50)
    assert w["diff_r"] == pytest.approx(0.5) and w["p"] < 0.001
    assert set(builtin_variants()) >= {"baseline", "worker_current"}


# ── end-to-end over a tiny cached dataset ──────────────────────────────────


def _write(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False, engine="pyarrow")


def _fixture(root: Path) -> None:
    from backtest.calendar import trading_days

    syms = {"AAA": 3, "BBB": 2, "CCC": 1.5}  # today's RVOL multiple
    pf = [{"date": D.isoformat(), "symbol": s, "atr14": "2.00", "adv14": "5000000",
           "prior_close": "100.00"} for s in syms]
    _write(pd.DataFrame(pf), root / "prefilter" / "2024.parquet")
    prior = trading_days(date.fromordinal(D.toordinal() - 30),
                         date.fromordinal(D.toordinal() - 1))[-14:]
    op5 = []
    for s, mult in syms.items():
        op5.append({"date": D.isoformat(), "symbol": s, "open": "100.00", "high": "101.00",
                    "low": "99.00", "close": "100.90", "volume": int(10000 * mult)})
        op5 += [{"date": p.isoformat(), "symbol": s, "open": "100", "high": "101",
                 "low": "99", "close": "100.5", "volume": 10000} for p in prior]
    df = pd.DataFrame(op5)
    for yr in ("2023", "2024"):
        part = df[df["date"].str.startswith(yr)]
        if not part.empty:
            _write(part, root / "opening5" / f"{yr}.parquet")
    # Only CCC gapped premarket → the narrowed worker universe (1 stock slot) is CCC
    _write(pd.DataFrame([
        {"date": D.isoformat(), "symbol": "CCC", "pm_last": "104.00", "pm_volume": 50000,
         "pm_bars": 30},
        {"date": D.isoformat(), "symbol": "AAA", "pm_last": "100.50", "pm_volume": 1000,
         "pm_bars": 5},
    ]), root / "premarket" / "2024.parquet")
    # Minute bars: every symbol breaks out at 09:35 and closes higher at 15:59
    mins = []
    for s in syms:
        for ts, o, h, lo, c in [
            ("2024-01-25T14:35:00+00:00", "101.00", "101.10", "100.90", "101.05"),
            ("2024-01-25T20:59:00+00:00", "103.00", "103.10", "102.90", "103.00"),
        ]:
            mins.append({"ts": ts, "symbol": s, "open": o, "high": h, "low": lo, "close": c,
                         "volume": 10000, "trade_count": 10, "vwap": o})
    _write(pd.DataFrame(mins), root / "minute" / "2024" / f"{D.isoformat()}.parquet")


def _cfg(sps: str = "0") -> RunConfig:
    zero = CostModel(commission_per_share=Decimal("0"), commission_min_per_order=Decimal("0"),
                     sec_fee_rate=Decimal("0"), taf_per_share_sold=Decimal("0"),
                     taf_max_per_trade=Decimal("0"), slippage_ticks_entry=0,
                     slippage_ticks_exit=0, slippage_per_share=Decimal(sps))
    return RunConfig(name="t", start=D, end=D, params=StrategyParams(allow_short=False),
                     costs=zero)


@needs_pyarrow
def test_variants_end_to_end_selects_expected_symbols(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib

    import backtest.cache
    importlib.reload(backtest.cache)
    _fixture(tmp_path)

    feats = CompositeFeatureSource([
        PremarketFeatureSource(tmp_path),
        StaticFeatureSource({D: {"BBB": {"catalyst_status": "CONFLICTING"}}}, name="agi"),
    ])
    variants = [
        Variant("baseline"),
        Variant("worker_current", "worker_current", worker_stock_slots=1),
        Variant("no_conflict", "paper", [exclude_catalyst_status("CONFLICTING")]),
    ]
    arms = run_variants(_cfg(), variants, tmp_path / "runs", feats, tmp_path)
    by = {a.name: a for a in arms}

    def traded(name: str) -> list[str]:
        df = pd.read_csv(tmp_path / "runs" / name / "trades.csv")
        return sorted(df["symbol"].tolist())

    assert traded("baseline") == ["AAA", "BBB", "CCC"]
    assert traded("worker_current") == ["CCC"]  # premarket-narrowed misses AAA/BBB
    assert traded("no_conflict") == ["AAA", "CCC"]
    assert by["no_conflict"].selection["vetoed"] == 1
    assert by["worker_current"].selection["avg_universe"] == 3  # CCC + SPY + QQQ
    assert by["baseline"].trades == 3 and by["baseline"].avg_r > 0

    report = render_report(arms, {"start": D, "end": D, "preset": "paper", "long_only": True,
                                  "slippage_per_share": "0", "slippage_ticks": 0,
                                  "features": feats.name})
    assert "≈1,570" in report and "| worker_current | 1 |" in report


@needs_pyarrow
def test_slippage_per_share_reduces_pnl(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib

    import backtest.cache
    importlib.reload(backtest.cache)
    _fixture(tmp_path)
    from backtest.engine import run_backtest

    r0 = run_backtest(_cfg("0"), tmp_path / "r0")
    r2 = run_backtest(_cfg("0.02"), tmp_path / "r2")
    t0, t2 = r0[0].trades[0], r2[0].trades[0]
    assert Decimal(t2.entry_price) - Decimal(t0.entry_price) == Decimal("0.02")
    assert Decimal(t0.exit_price) - Decimal(t2.exit_price) == Decimal("0.02")
    assert Decimal(t0.net_pnl) - Decimal(t2.net_pnl) == Decimal("0.04") * t0.qty


@needs_pyarrow
def test_cli_variants_writes_report(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path))
    import importlib

    import backtest.cache
    importlib.reload(backtest.cache)
    _fixture(tmp_path)
    import backtest.cli as cli
    monkeypatch.setattr(cli, "RUNS_DIR", tmp_path / "runs")
    rc = cli.main(["variants", "--start", D.isoformat(), "--end", D.isoformat(),
                   "--variants", "baseline,worker_current", "--slippage-per-share", "0.02",
                   "--name", "v"])
    assert rc == 0
    out = tmp_path / "runs" / "v"
    data = json.loads((out / "variants.json").read_text())
    assert [a["name"] for a in data["arms"]] == ["baseline", "worker_current"]
    assert data["meta"]["slippage_per_share"] == "0.02"
    assert "Significance" in (out / "variants.md").read_text()
    assert cli.main(["variants", "--start", "2024-01-25", "--end", "2024-01-25",
                     "--variants", "nope"]) == 1


# ── data-integrity fixes: pagination, unavailable days, partial downloads ──


def test_alt_agi_source_paginates_and_tracks_unavailable_days(tmp_path: Path):
    from backtest.features import AGI_PAGE_LIMIT

    recs = [_rec("2024-01-25T13:00:00Z", [{"symbol": f"S{i}", "status": "CONFIRMED"}])
            for i in range(AGI_PAGE_LIMIT + 5)]
    offsets: list[int] = []

    def fetch(url, params, headers):
        off = params["offset"]
        offsets.append(off)
        page = recs[off: off + AGI_PAGE_LIMIT]
        return {"items": page, "has_more": len(page) == AGI_PAGE_LIMIT}

    src = AltAgiFeatureSource("http://agi", cache_dir=tmp_path, fetch=fetch)
    feats = src.features_for(D, [f"S{i}" for i in range(AGI_PAGE_LIMIT + 5)])
    assert offsets == [0, AGI_PAGE_LIMIT]
    assert len(feats) == AGI_PAGE_LIMIT + 5       # records past the first page are kept
    assert src.unavailable_days == set()

    def boom(*_):
        raise RuntimeError("down")

    bad = AltAgiFeatureSource("http://agi", cache_dir=tmp_path / "y", fetch=boom)
    assert bad.features_for(D, ["A"]) == {}
    assert bad.unavailable_days == {D}            # outage ≠ "no catalyst"


def test_alt_agi_source_refuses_to_truncate(tmp_path: Path, monkeypatch):
    import backtest.features as feat_mod

    monkeypatch.setattr(feat_mod, "AGI_MAX_PAGES", 2)
    rec = _rec("2024-01-25T13:00:00Z", [{"symbol": "A", "status": "CONFIRMED"}])

    def endless(url, params, headers):
        return {"items": [rec] * feat_mod.AGI_PAGE_LIMIT, "has_more": True}

    src = AltAgiFeatureSource("http://agi", cache_dir=tmp_path, fetch=endless)
    assert src.features_for(D, ["A"]) == {}
    assert src.unavailable_days == {D}
    assert not (tmp_path / f"{D}.json").exists()


def test_render_report_warns_on_unavailable_agi_days():
    meta = {"start": D, "end": D, "preset": "paper", "long_only": True,
            "slippage_per_share": "0", "slippage_ticks": 0, "features": "x",
            "agi_unavailable_days": ["2024-01-25"]}
    assert "alt-agi unavailable on 1 day(s)" in render_report([], meta)


def test_cli_catalyst_variant_requires_agi_url(monkeypatch):
    import backtest.cli as cli

    monkeypatch.delenv("ALT_AGI_API_URL", raising=False)
    assert cli.main(["variants", "--start", "2024-01-25", "--end", "2024-01-25",
                     "--variants", "baseline,baseline_confirmed_catalyst"]) == 1


def test_premarket_partial_download_not_marked_complete(tmp_path: Path, monkeypatch):
    import backtest.download as dl
    from backtest.cache import Manifest

    monkeypatch.setattr(dl, "PREFILTER_DIR", tmp_path / "pf")
    monkeypatch.setattr(dl, "PREMARKET_DIR", tmp_path / "pm")
    (tmp_path / "pf").mkdir()
    syms = [f"S{i:03d}" for i in range(dl.PREMARKET_BATCH + 1)]       # → 2 batches
    monkeypatch.setattr(dl, "read_parquet",
                        lambda p: pd.DataFrame({"date": [D.isoformat()] * len(syms),
                                                "symbol": syms}))
    (tmp_path / "pf" / f"{D.year}.parquet").touch()
    written: list = []
    monkeypatch.setattr(dl, "write_parquet", lambda df, p: written.append(p))

    class _Client:
        calls = 0

        def get_bars(self, batch, **_):
            _Client.calls += 1
            if _Client.calls == 2:
                raise RuntimeError("429")
            return {}

    m = Manifest(tmp_path / "manifest.json")
    dl.download_premarket(_Client(), m, D, D)
    assert _Client.calls == 2
    assert not m.is_complete("premarket", D.isoformat())   # retried on the next run
    dl.download_premarket(_Client(), m, D, D)               # retry: both batches succeed
    assert _Client.calls == 4
    assert m.is_complete("premarket", D.isoformat())


# ── unadjusted price floor: future splits must not move names across $5 ──


def _daily_rows(close: str, n: int = 30) -> list[dict]:
    c = Decimal(close)
    return [{"date": f"2024-01-{i + 1:02d}", "high": str(c + 1), "low": str(c - 1),
             "close": close, "volume": 2_000_000} for i in range(n)]


def test_prefilter_price_floor_uses_unadjusted_close():
    from backtest.download import _compute_prefilter_row

    # Traded at $2, later reverse split 1:10 → adjusted history shows $20.
    rows = _daily_rows("20")
    raw = {r["date"]: "2" for r in rows}
    assert _compute_prefilter_row("RS", D, rows) is not None          # old: wrongly kept
    assert _compute_prefilter_row("RS", D, rows, raw) is None          # raw $2 < $5 floor
    # Traded at $30, later forward split 1:10 → adjusted shows $3 (ATR still > 0.50).
    fwd = _daily_rows("3")
    kept = _compute_prefilter_row("FS", D, fwd, {r["date"]: "30" for r in fwd})
    assert kept is not None and kept["prior_close_raw"] == "30"
    assert kept["prior_close"] == "3"                                  # ratios stay adjusted


def test_split_factor_and_worker_universe_use_raw_price():
    from backtest.universe import split_factor

    assert split_factor({"prior_close": "20", "prior_close_raw": "2"}) == Decimal("0.1")
    assert split_factor({"prior_close": "20", "prior_close_raw": ""}) == 1   # unknown → 1
    assert split_factor({"prior_close": "20"}) == 1
    feats = {
        "RS": {"prior_close": Decimal("20"), "prior_close_raw": Decimal("2"),
               "adv14": Decimal("5000000"), "premarket_change_pct": Decimal("0.05")},
        "OK": {"prior_close": Decimal("20"), "adv14": Decimal("5000000"),
               "premarket_change_pct": Decimal("0.05")},
    }
    picked = reconstruct_worker_universe(feats)
    assert "RS" not in picked and "OK" in picked


def test_download_daily_raw_writes_close_only(tmp_path: Path, monkeypatch):
    import backtest.download as dl
    from backtest.cache import Manifest

    monkeypatch.setattr(dl, "ASSETS_PATH", tmp_path / "assets.parquet")
    (tmp_path / "assets.parquet").touch()
    monkeypatch.setattr(dl, "read_parquet", lambda p: pd.DataFrame({"symbol": ["A"]}))
    monkeypatch.setattr(dl, "DAILY_RAW_DIR", tmp_path / "daily_raw")
    written: dict = {}
    monkeypatch.setattr(dl, "write_parquet", lambda df, p: written.update({p: df}))
    seen: dict = {}

    class _Client:
        def get_bars(self, batch, **kw):
            seen.update(kw)
            return {"A": [{"t": "2024-01-02T05:00:00Z", "o": 1, "h": 2, "l": 1, "c": "1.5",
                           "v": 10}]}

    m = Manifest(tmp_path / "manifest.json")
    dl.download_daily(_Client(), m, start=date(2024, 1, 1), end=date(2024, 1, 31),
                      adjustment="raw")
    assert seen["adjustment"] == "raw"
    (path, df), = written.items()
    assert path == tmp_path / "daily_raw" / "2024.parquet"
    assert list(df.columns) == ["symbol", "date", "close"]
    assert m.is_complete("daily_raw", "2024") and not m.is_complete("daily", "2024")


@needs_pyarrow
def test_prefilter_bisect_matches_bruteforce(tmp_path: Path, monkeypatch):
    """The O(log n) 'bars before d' lookup must produce exactly the rows of the old
    full-history scan (which took ~10 h on 2016-2023)."""
    import backtest.download as dl
    from backtest.cache import Manifest
    from backtest.calendar import trading_days

    monkeypatch.setattr(dl, "DAILY_DIR", tmp_path / "daily")
    monkeypatch.setattr(dl, "DAILY_RAW_DIR", tmp_path / "daily_raw")
    monkeypatch.setattr(dl, "PREFILTER_DIR", tmp_path / "pf")
    hist = trading_days(date(2023, 10, 2), date(2024, 1, 31))
    rows = []
    for k, sym in enumerate(["AAA", "BBB", "CCC"]):
        for j, d in enumerate(hist):
            c = Decimal(10 + k * 7) + Decimal(j % 9) / 4
            rows.append({"symbol": sym, "date": d.isoformat(), "open": str(c),
                         "high": str(c + 1 + k), "low": str(c - 1), "close": str(c),
                         "volume": 1_500_000 + 1000 * j, "vwap": str(c), "trade_count": 1})
    df = pd.DataFrame(rows)
    (tmp_path / "daily").mkdir()
    for yr in (2023, 2024):
        df[df["date"].str.startswith(str(yr))].to_parquet(tmp_path / "daily" / f"{yr}.parquet")
    dl.download_prefilter(Manifest(tmp_path / "m.json"), date(2024, 1, 2), date(2024, 1, 31))
    got = pd.concat([pd.read_parquet(p) for p in sorted((tmp_path / "pf").glob("*.parquet"))])

    by_sym: dict = {}
    for r in rows:
        by_sym.setdefault(r["symbol"], []).append(r)
    expected = []
    for d in trading_days(date(2024, 1, 2), date(2024, 1, 31)):
        for sym, bars in by_sym.items():
            row = dl._compute_prefilter_row(
                sym, d, [b for b in bars if b["date"] < d.isoformat()])
            if row:
                expected.append(row)
    key = ["date", "symbol"]
    assert len(expected) > 20
    assert (got.sort_values(key).to_dict("records")
            == pd.DataFrame(expected).sort_values(key).to_dict("records"))


def test_requestable_symbols_and_split_on_400():
    import httpx

    import backtest.download as dl

    assert dl.requestable_symbols(["XOM", "BRK.B", "609CVR022", "ahpaw", "CTACU_DELISTED",
                                   "OPP-C", "42968f108"]) == ["XOM", "BRK.B"]

    calls: list = []

    class _Client:
        def get_bars(self, batch, **kw):
            calls.append(list(batch))
            if "BAD" in batch:
                req = httpx.Request("GET", "http://x")
                raise httpx.HTTPStatusError("400", request=req,
                                            response=httpx.Response(400, request=req))
            return {s: [{"t": "2024-01-02T00:00:00Z", "c": 1}] for s in batch}

    n = [0]
    out = dl.get_bars_resilient(_Client(), ["A", "B", "BAD", "C"], n, timeframe="1Day")
    assert set(out) == {"A", "B", "C"}        # neighbours of the bad symbol survive
    assert n[0] == len(calls) and n[0] > 1


def test_get_bars_resilient_propagates_non_400():
    import httpx

    import backtest.download as dl

    class _Client:
        def get_bars(self, batch, **kw):
            req = httpx.Request("GET", "http://x")
            raise httpx.HTTPStatusError("403", request=req,
                                        response=httpx.Response(403, request=req))

    with pytest.raises(httpx.HTTPStatusError):
        dl.get_bars_resilient(_Client(), ["A", "B"])
