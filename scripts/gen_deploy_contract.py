"""Generate (or check) contracts/deploy-contract.json: what this image needs from a deployment.

    python scripts/gen_deploy_contract.py           # write the file
    python scripts/gen_deploy_contract.py --check   # exit 1 if the file is stale (CI)

The deploy repo (rrbanda/alt-infra) reads this file from the exact pinned image
(/app/contracts/deploy-contract.json). It checks that its config only uses names this code
knows: env keys, metric names in alert rules, secrets the entrypoint expects. A rename here
then fails the deploy preflight, not production.

Everything is read from the source with the AST (never imported), so it is deterministic
and needs no optional dependency (prometheus_client is not installed in CI).
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "contracts" / "deploy-contract.json"
SCHEMA_VERSION = 1
METRIC_TYPES = {"Counter": "counter", "Gauge": "gauge", "Histogram": "histogram",
                "Summary": "summary"}
ENV_SOURCE_DIRS = ("app", "ops/portable")


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


def metrics() -> list[dict[str, str]]:
    found: dict[str, str] = {}
    for node in ast.walk(_parse(ROOT / "app" / "metrics.py")):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in METRIC_TYPES and node.args
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            found[node.args[0].value] = METRIC_TYPES[node.func.id]
    return [{"name": n, "type": t, "samples": _samples(n, t)} for n, t in sorted(found.items())]


def _samples(name: str, kind: str) -> list[str]:
    """The series names Prometheus exposes for a metric (prometheus_client conventions)."""
    if kind == "counter":
        base = name.removesuffix("_total")
        return [f"{base}_total", f"{base}_created"]
    if kind == "histogram":
        return [f"{name}_bucket", f"{name}_sum", f"{name}_count", f"{name}_created"]
    if kind == "summary":
        return [name, f"{name}_sum", f"{name}_count", f"{name}_created"]
    return [name]


def _literal(node: ast.expr | None) -> Any:
    try:
        value = ast.literal_eval(node) if node is not None else None
    except ValueError:
        return None
    return value if isinstance(value, (str, int, float, bool)) else None


def _field_default(value: ast.expr) -> tuple[Any, bool]:
    """(default, secret) of a Settings field: `= Field(default=..., repr=False)` or `= x`."""
    if isinstance(value, ast.Call) and getattr(value.func, "id", "") == "Field":
        kw = {k.arg: k.value for k in value.keywords if k.arg}
        secret = isinstance(kw.get("repr"), ast.Constant) and kw["repr"].value is False
        default = kw.get("default", value.args[0] if value.args else None)
        return (None if secret else _literal(default)), secret
    return _literal(value), False


def settings_env() -> dict[str, dict[str, Any]]:
    tree = _parse(ROOT / "app" / "config.py")
    cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "Settings")
    out: dict[str, dict[str, Any]] = {}
    for stmt in cls.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) \
                and stmt.target.id.isupper():
            default, secret = _field_default(stmt.value) if stmt.value is not None else (None, False)
            entry: dict[str, Any] = {"source": "settings"}
            if secret:
                entry["secret"] = True
            elif default is not None:
                entry["default"] = default
            out[stmt.target.id] = entry
    return out


def direct_env() -> set[str]:
    """os.environ.get("X"), os.environ["X"], os.getenv("X") with a literal name."""
    names: set[str] = set()
    for d in ENV_SOURCE_DIRS:
        for path in sorted((ROOT / d).rglob("*.py")):
            for node in ast.walk(_parse(path)):
                name = None
                if isinstance(node, ast.Call) and node.args:
                    f = node.func
                    is_get = (isinstance(f, ast.Attribute) and f.attr == "get"
                              and isinstance(f.value, ast.Attribute) and f.value.attr == "environ")
                    is_getenv = isinstance(f, ast.Attribute) and f.attr == "getenv"
                    if is_get or is_getenv:
                        name = _literal(node.args[0])
                elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) \
                        and node.value.attr == "environ":
                    name = _literal(node.slice)
                if isinstance(name, str) and name.isupper():
                    names.add(name)
    return names


def secret_env() -> dict[str, list[str]]:
    """The entrypoint's (ENV, [secret file candidates]) table (ops/portable/runtime.py)."""
    out: dict[str, list[str]] = {}
    for node in ast.walk(_parse(ROOT / "ops" / "portable" / "runtime.py")):
        if isinstance(node, ast.Tuple) and len(node.elts) == 2:
            key, cands = node.elts
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value.isupper() \
                    and isinstance(cands, ast.List):
                values = [_literal(c) for c in cands.elts]
                if values and all(isinstance(v, str) for v in values):
                    out[key.value] = values  # type: ignore[assignment]
    return dict(sorted(out.items()))


def setup_secret_files() -> list[list[str]]:
    """Secret files the setup-db init container reads: one candidate list per secret."""
    out: list[list[str]] = []
    for node in ast.walk(_parse(ROOT / "ops" / "portable" / "setup_db.py")):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_read_secret":
            cands = [_literal(a) for a in node.args]
            if cands and all(isinstance(c, str) for c in cands):
                out.append(cands)  # type: ignore[arg-type]
    return sorted(out)


def roles() -> list[str]:
    """Roles the entrypoint accepts: literals compared with `role ==` in runtime.py."""
    found: set[str] = set()
    for node in ast.walk(_parse(ROOT / "ops" / "portable" / "runtime.py")):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) \
                and node.left.id == "role":
            for comp in node.comparators:
                if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                    found.add(comp.value)
    return sorted(found)


def build() -> dict[str, Any]:
    env = settings_env()
    for name in sorted(direct_env() - env.keys()):
        env[name] = {"source": "direct"}
    for name in secret_env():
        entry = env.setdefault(name, {"source": "secret-file"})
        entry["secret"] = True
        entry.pop("default", None)   # never record a default for a secret
    return {
        "schema_version": SCHEMA_VERSION,
        "repo": "rrbanda/alt-backend",
        "images": ["alt-backend-paper", "alt-backend-reader"],
        "path_in_image": "/app/contracts/deploy-contract.json",
        "roles": roles(),
        "env": dict(sorted(env.items())),
        "secret_env": secret_env(),
        "setup_secret_files": setup_secret_files(),
        "metrics": metrics(),
    }


def render() -> str:
    return json.dumps(build(), indent=2, sort_keys=False) + "\n"


def main(argv: list[str]) -> int:
    text = render()
    if "--check" in argv:
        if not OUT.is_file() or OUT.read_text() != text:
            print(f"{OUT} is stale: run python scripts/gen_deploy_contract.py", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text)
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
