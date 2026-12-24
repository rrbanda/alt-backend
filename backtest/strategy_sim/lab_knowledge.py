"""The Strategy Lab knowledge catalog (alt-agi spec 0015): what the research skill reads.

    python -m backtest.strategy_sim.lab_knowledge build        # print the catalog
    python -m backtest.strategy_sim.lab_knowledge publish      # PUT /v1/lab/knowledge

Built from records only, never from prompts, so ``@analyst`` cites them instead of guessing:

- alt-data **findings** with their ``do_not_retry`` lists;
- **datasets** and their windows;
- the **cost model** the trial runner charges, plus the calibration records;
- the **pass templates** (fixed floors) and trial windows;
- the **global trial count** that deflates every new Sharpe;
- the SDK's **building blocks** (the functions generated code must reuse) and what v1 can't
  express.

``version`` is a digest of the content, so an unchanged catalog republishes as the same version
and alt-agi keeps every version immutable.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
import yaml

from backtest.strategy_sim.simulator import BASE_COSTS, STRESS_COSTS
from backtest.strategy_sim.trial import (
    DEV_WINDOW,
    HOLDOUT_WINDOW,
    TEMPLATES,
    global_trials,
    recorded_lab_specs,
)

ROOT = Path(__file__).resolve().parents[2]
SDK_MODULES = ("indicators", "screens", "sizing")
SCHEMA_VERSION = "lab-knowledge/1"
V1_LIMITS = (
    "daily bars only: decisions after the close, fills at the next open or close",
    "long only: no shorting, no leverage, no options",
    "US-listed stocks and ETFs in the survivorship-clean panel (2016-2026)",
    "no intraday data, news or fundamentals inside a strategy",
)


def _front_matter(path: Path) -> dict[str, Any]:
    text = path.read_text()
    if not text.startswith("---"):
        return {}
    doc = yaml.safe_load(text.split("---", 2)[1]) or {}
    return doc if isinstance(doc, dict) else {}


def findings(alt_data: Path) -> list[dict[str, Any]]:
    out = []
    for f in sorted((alt_data / "findings").glob("F-*.md")):
        fm = _front_matter(f)
        out.append({k: fm.get(k) for k in ("id", "title", "status", "kind", "family", "date",
                                            "implication", "do_not_retry", "evidence")})
    return [json.loads(json.dumps(x, default=str)) for x in out]


def datasets(alt_data: Path) -> list[dict[str, Any]]:
    out = []
    for f in sorted((alt_data / "datasets").glob("*.yaml")):
        d = yaml.safe_load(f.read_text()) or {}
        out.append({"id": d.get("id"), "kind": d.get("kind"), "status": d.get("status"),
                    "period": d.get("period"), "source": d.get("source"),
                    "supersedes": d.get("supersedes")})
    return [json.loads(json.dumps(x, default=str)) for x in out]


def calibrations(alt_data: Path) -> list[dict[str, Any]]:
    out = []
    for f in sorted((alt_data / "calibration").glob("*.yaml")):
        d = yaml.safe_load(f.read_text()) or {}
        out.append({"id": d.get("id"), "measures": d.get("measures"), "status": d.get("status"),
                    "values": d.get("values"), "caveats": d.get("caveats")})
    return [json.loads(json.dumps(x, default=str)) for x in out]


def sdk_building_blocks(root: Path = ROOT) -> list[dict[str, str]]:
    """Public functions of the SDK primitives with their signatures and first doc line."""
    out = []
    for mod in SDK_MODULES:
        tree = ast.parse((root / "app" / "strategy_sdk" / f"{mod}.py").read_text())
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                doc = (ast.get_docstring(node) or "").strip().splitlines()
                out.append({"name": f"app.strategy_sdk.{mod}.{node.name}",
                            "signature": f"{node.name}({ast.unparse(node.args)})",
                            "summary": doc[0] if doc else ""})
    return out


def build_catalog(alt_data: Path) -> dict[str, Any]:
    g = global_trials(alt_data, extra=0)
    body: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "findings": findings(alt_data),
        "datasets": datasets(alt_data),
        "cost_model": {
            "charged_by_trials": {
                "base": {"stock_side_bps": float(BASE_COSTS.stock_side) * 1e4,
                         "cash_side_bps": float(BASE_COSTS.bil_side) * 1e4},
                "stress": {"stock_side_bps": float(STRESS_COSTS.stock_side) * 1e4,
                           "cash_side_bps": float(STRESS_COSTS.bil_side) * 1e4},
                "note": "per side; uninvested cash is parked in BIL; a verdict must survive "
                        "the stress costs",
            },
            "calibrations": calibrations(alt_data),
        },
        "trial_rules": {
            "templates": {k: asdict(t) for k, t in TEMPLATES.items()},
            "development_window": list(DEV_WINDOW), "holdout_window": list(HOLDOUT_WINDOW),
            "overrides": "a spec may only tighten a template; the holdout opens only after "
                         "development passes",
        },
        "global_trials": {"n_trials": g.n_trials, "development_sharpes": list(g.sharpe_values),
                          "recorded_lab_specs": recorded_lab_specs(alt_data),
                          "note": "every new trial adds one; deflated Sharpe uses this n"},
        "sdk": {"building_blocks": sdk_building_blocks(), "v1_limits": list(V1_LIMITS),
                "decisions": ["Enter", "Exit", "RaiseStop", "Rebalance"]},
    }
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
    return {"version": digest, **body}


def publish(catalog: dict[str, Any], base_url: str, token: str,
            transport: httpx.BaseTransport | None = None) -> int:
    if not token:
        raise ValueError("missing alt-agi token")
    with httpx.Client(base_url=base_url.rstrip("/"), timeout=30.0, transport=transport,
                      headers={"Authorization": f"Bearer {token}"}) as http:
        r = http.put("/v1/lab/knowledge", json=catalog)
        r.raise_for_status()
        return r.status_code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["build", "publish"])
    args = ap.parse_args(argv)
    alt_data = Path(os.environ.get("ALT_DATA_DIR", str(Path.home() / "workspace/alt-data")))
    catalog = build_catalog(alt_data)
    if args.cmd == "build":
        print(json.dumps(catalog, indent=1))
        return 0
    status = publish(catalog, os.environ.get("ALT_AGI_API_URL", "http://localhost:8090"),
                     os.environ.get("ALT_AGI_EXPERIMENT_RUNNER_TOKEN", ""))
    print(json.dumps({"published": catalog["version"], "status": status}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
