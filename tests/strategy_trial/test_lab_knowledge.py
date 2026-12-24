"""The lab knowledge catalog is built from records, versioned by content."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from backtest.strategy_sim import lab_knowledge as lk


def _alt_data(root: Path) -> Path:
    (root / "findings").mkdir(parents=True)
    (root / "findings" / "F-0009-x.md").write_text(
        "---\nid: F-0009\ntitle: swing fails\nstatus: active\nkind: no-edge\ndate: 2026-12-23\n"
        "family: swing\nevidence: [T-1]\nimplication: stop\ndo_not_retry:\n"
        "  - daily single-stock swing at 15+ bps\n---\n\n# body\n")
    (root / "datasets").mkdir()
    (root / "datasets" / "d.yaml").write_text(
        "id: daily-sip\nkind: reference\nstatus: published\nperiod: {start: '2015-10-01', "
        "end: '2026-12-18'}\n")
    (root / "calibration").mkdir()
    (root / "calibration" / "c.yaml").write_text("id: C-1\nmeasures: slippage\nstatus: x\n")
    (root / "trials" / "T-1").mkdir(parents=True)
    (root / "trials" / "T-1" / "trial.yaml").write_text("trials_counted: 12\narms: []\n")
    return root


def test_catalog_carries_findings_costs_rules_and_trial_count(tmp_path: Path) -> None:
    c = lk.build_catalog(_alt_data(tmp_path))
    assert c["findings"][0]["do_not_retry"] == ["daily single-stock swing at 15+ bps"]
    assert c["datasets"][0]["period"]["end"] == "2026-12-18"
    assert c["cost_model"]["charged_by_trials"]["base"]["stock_side_bps"] == 15.0
    assert c["cost_model"]["charged_by_trials"]["stress"]["stock_side_bps"] == 30.0
    assert c["global_trials"]["n_trials"] == 12 and c["global_trials"]["recorded_lab_specs"] == []
    assert "beat-cash-v1" in c["trial_rules"]["templates"]
    names = {b["name"] for b in c["sdk"]["building_blocks"]}
    assert "app.strategy_sdk.screens.above_sma" in names
    assert "app.strategy_sdk.indicators.atr" in names


def test_version_is_a_content_digest(tmp_path: Path) -> None:
    root = _alt_data(tmp_path)
    a, b = lk.build_catalog(root), lk.build_catalog(root)
    assert a["version"] == b["version"]
    (root / "trials" / "T-2").mkdir()
    (root / "trials" / "T-2" / "trial.yaml").write_text("arms: [{name: A, change: x}]\n")
    assert lk.build_catalog(root)["version"] != a["version"]


def test_publish_puts_with_the_runner_token(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={})

    catalog = lk.build_catalog(_alt_data(tmp_path))
    assert lk.publish(catalog, "http://agi/", "tok", httpx.MockTransport(handler)) == 200
    assert seen[0].method == "PUT" and seen[0].url.path == "/v1/lab/knowledge"
    assert seen[0].headers["Authorization"] == "Bearer tok"
    assert json.loads(seen[0].content)["version"] == catalog["version"]


def test_recorded_lab_specs_come_from_trial_provenance(tmp_path: Path) -> None:
    root = _alt_data(tmp_path)
    (root / "trials" / "T-lab").mkdir()
    (root / "trials" / "T-lab" / "trial.yaml").write_text(
        "arms: [{name: A, change: x}]\nprovenance: {dataset: d, code_commit: c, lab_spec_id: spec_ab12}\n")
    assert lk.build_catalog(root)["global_trials"]["recorded_lab_specs"] == ["spec_ab12"]
