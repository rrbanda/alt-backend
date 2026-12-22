"""contracts/deploy-contract.json is generated from the code and must never go stale.

rrbanda/alt-infra validates its deploy config against this file read from the pinned image,
so a renamed setting, metric or secret has to show up here in the same commit.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _gen():
    spec = importlib.util.spec_from_file_location("gen_deploy_contract",
                                                  ROOT / "scripts" / "gen_deploy_contract.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_committed_contract_is_up_to_date() -> None:
    assert _gen().main(["--check"]) == 0, "run: python scripts/gen_deploy_contract.py"


def test_stale_contract_is_detected(tmp_path, monkeypatch) -> None:
    gen = _gen()
    stale = tmp_path / "deploy-contract.json"
    stale.write_text("{}\n")
    monkeypatch.setattr(gen, "OUT", stale)
    assert gen.render() != stale.read_text()
    assert gen.main(["--check"]) == 1


def test_contract_covers_what_the_deploy_depends_on() -> None:
    c = json.loads((ROOT / "contracts" / "deploy-contract.json").read_text())
    assert c["schema_version"] == 1 and c["path_in_image"] == "/app/contracts/deploy-contract.json"
    assert c["roles"] == ["allocator", "api", "orb-worker"]
    # entrypoint secret-file mapping, and every mapped secret is flagged secret in env
    assert set(c["secret_env"]) == {"POSTGRES_PASSWORD", "ALPACA_KEY_ID", "ALPACA_SECRET_KEY",
                                    "ALPACA_EXPECTED_ACCOUNT_NUMBER", "ALT_AGI_API_TOKEN",
                                    "AGENT_API_KEY", "DESK_ASSERTION_SECRET"}
    assert all(c["env"][k].get("secret") for k in c["secret_env"])
    # secret defaults are never written into the contract
    assert all("default" not in v for v in c["env"].values() if v.get("secret"))
    samples = {s for m in c["metrics"] for s in m["samples"]}
    # the series alt-infra's alert rules use
    assert {"orb_worker_heartbeat_timestamp_seconds", "orb_market_session_active",
            "orb_positions_open"} <= samples
    assert "orb_fills_total" in samples and "orb_fills_total_total" not in samples
    assert c["env"]["ALTOGUARDA_ORB_METRICS_PORT"]["default"] == 9108
