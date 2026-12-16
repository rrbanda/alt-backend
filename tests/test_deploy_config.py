"""Deploy configuration: CI (ansible) and kube/apply.sh use the same scoped alt-agi tokens.

Renders ansible/templates/kube-secrets.yml.j2 with dummy vault values (Ansible's
``hash`` and ``to_json`` filters are re-implemented here), parses every playbook and the
Mac deploy workflow, and checks the market-hours guard. No ansible, podman or vault.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

jinja2 = pytest.importorskip("jinja2")

ROOT = Path(__file__).resolve().parents[1]
ANSIBLE = ROOT / "ansible"

# These are repository-level checks of the deploy configuration (kube/, ansible/,
# .github/). The paper-release signer runs the suite inside the built image, which
# intentionally ships none of those directories — skip there rather than fail.
pytestmark = pytest.mark.skipif(
    not (ANSIBLE.is_dir() and (ROOT / ".github" / "workflows").is_dir() and (ROOT / "kube").is_dir()),
    reason="deploy configuration (kube/, ansible/, .github/) is not part of the runtime image",
)
WORKFLOW = ROOT / ".github" / "workflows" / "mac-deploy.yml"
ET = ZoneInfo("America/New_York")
TOKEN_RE = r"^[A-Za-z0-9_-]{32,}$"

EXPECTED_SCOPES = {
    "pipeline": ["write"], "orb-worker": ["write"], "api": ["read"], "reader": ["read"],
    "alt-ui": ["read"], "hermes": ["write"], "operator": ["admin"],
}
# Least privilege: every machine principal (incl. pipeline) is limited to the paper
# environment; only the human operator is unrestricted (no "environments" key).
EXPECTED_ENVIRONMENTS = {
    "pipeline": ["paper"], "orb-worker": ["paper"], "api": ["paper"], "reader": ["paper"],
    "alt-ui": ["paper"], "hermes": ["paper"],
}


def _vault() -> dict[str, str]:
    v = {
        "vault_db_admin_password": "db-admin-pw",
        "vault_executor_db_password": "exec-pw",
        "vault_reader_db_password": "reader-pw",
        "vault_alpaca_key_id": "AKDUMMY",
        "vault_alpaca_secret_key": "secretdummy",
        "vault_alpaca_account_number": "PA000000",
        "vault_agent_api_key": "reader-inbound-key-" + "k" * 24,
    }
    for name in EXPECTED_SCOPES:
        v[f"vault_alt_agi_token_{name.replace('-', '_')}"] = f"tok-{name}-".ljust(43, "x")
    return v


def _ansible_hash(value: str, algo: str = "sha1") -> str:
    return hashlib.new(algo, str(value).encode("utf-8")).hexdigest()


def _render(vault: dict[str, str]) -> list[dict]:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(ANSIBLE / "templates")),
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,  # Ansible's template module default
    )
    env.filters["hash"] = _ansible_hash
    env.filters["to_json"] = lambda v: json.dumps(v)
    out = env.get_template("kube-secrets.yml.j2").render(**vault)
    return [d for d in yaml.safe_load_all(out) if d]


def _by_name(docs: list[dict]) -> dict[str, dict[str, str]]:
    return {d["metadata"]["name"]: d["stringData"] for d in docs}


# ── template ────────────────────────────────────────────────────────────────


def test_template_renders_six_secrets_with_scoped_tokens():
    vault = _vault()
    secrets = _by_name(_render(vault))
    assert set(secrets) == {
        "altoguarda-db-env", "altoguarda-api-env", "altoguarda-worker-env",
        "altoguarda-reader-env", "altoguarda-pgpassword-env", "altoguarda-agi-runtime-env",
    }
    for secret, var in (("altoguarda-worker-env", "orb_worker"), ("altoguarda-api-env", "api"),
                        ("altoguarda-reader-env", "reader")):
        assert secrets[secret]["ALT_AGI_API_TOKEN"] == vault[f"vault_alt_agi_token_{var}"]

    rt = secrets["altoguarda-agi-runtime-env"]
    assert "ALT_AGI_API_TOKEN" not in rt  # shared legacy token retired
    assert rt["ALT_AGI_PIPELINE_API_TOKEN"] == vault["vault_alt_agi_token_pipeline"]
    assert rt["ALT_AGI_DETERMINISTIC_PRODUCERS"] == "pipeline"
    assert rt["ALT_AGI_BACKEND_READ_TOKEN"] == vault["vault_agent_api_key"]  # reader inbound key

    principals = json.loads(rt["ALT_AGI_API_TOKENS"])
    assert [p["name"] for p in principals] == list(EXPECTED_SCOPES)
    for p in principals:
        token = vault[f"vault_alt_agi_token_{p['name'].replace('-', '_')}"]
        assert p["token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
        assert p["scopes"] == EXPECTED_SCOPES[p["name"]]
        expected_keys = {"name", "token_sha256", "scopes"} | (
            {"environments"} if p["name"] in EXPECTED_ENVIRONMENTS else set())
        assert set(p) == expected_keys
        assert p.get("environments") == EXPECTED_ENVIRONMENTS.get(p["name"])


def test_shared_agent_key_is_never_an_alt_agi_token():
    vault = _vault()
    for name, data in _by_name(_render(vault)).items():
        assert data.get("ALT_AGI_API_TOKEN") != vault["vault_agent_api_key"], name
    # no raw token in the digest list
    rt = _by_name(_render(vault))["altoguarda-agi-runtime-env"]
    for name in EXPECTED_SCOPES:
        raw = vault[f"vault_alt_agi_token_{name.replace('-', '_')}"]
        assert raw not in rt["ALT_AGI_API_TOKENS"]


def test_template_fails_when_a_token_is_missing():
    vault = _vault()
    del vault["vault_alt_agi_token_hermes"]
    with pytest.raises(jinja2.UndefinedError):
        _render(vault)


def test_principals_match_kube_apply_sh():
    """Same principal names and scopes in both deploy paths."""
    src = (ROOT / "kube" / "apply.sh").read_text()
    entries = re.findall(r'_entry\("([\w-]+)",\s*"\w+",\s*\[([^\]]*)\](?:,\s*\[([^\]]*)\])?\)', src)
    from_apply = {n: [s.strip().strip('"') for s in sc.split(",")] for n, sc, _ in entries}
    envs_apply = {n: [e.strip().strip('"') for e in ev.split(",")] for n, _, ev in entries if ev}
    assert from_apply == EXPECTED_SCOPES
    assert envs_apply == EXPECTED_ENVIRONMENTS
    for name in EXPECTED_SCOPES:
        assert f"ensure_token {name})" in src


# ── playbooks ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", sorted(
    [*ANSIBLE.glob("*.yml"), *ANSIBLE.glob("vars/*.yml"), *ANSIBLE.glob("tasks/*.yml"),
     WORKFLOW], key=str), ids=lambda p: str(p.relative_to(ROOT)))
def test_yaml_parses(path):
    if path.name == "secrets.yml":
        pytest.skip("ansible-vault encrypted")
    assert yaml.safe_load(path.read_text()) is not None


def test_agi_token_vars_cover_every_template_variable():
    doc = yaml.safe_load((ANSIBLE / "vars" / "agi_tokens.yml").read_text())
    token_vars = doc["agi_token_vars"]
    assert set(token_vars) == set(EXPECTED_SCOPES)
    assert set(token_vars.values()) == {
        f"vault_alt_agi_token_{n.replace('-', '_')}" for n in EXPECTED_SCOPES
    }
    tpl = (ANSIBLE / "templates" / "kube-secrets.yml.j2").read_text()
    assert set(re.findall(r"vault_alt_agi_token_\w+", tpl)) == set(token_vars.values())


def test_token_assert_regex_and_wiring():
    tasks = yaml.safe_load((ANSIBLE / "tasks" / "assert_agi_tokens.yml").read_text())
    that = " ".join(tasks[0]["ansible.builtin.assert"]["that"])
    assert f"match('{TOKEN_RE}')" in that
    assert tasks[0]["loop"] == "{{ agi_token_vars | dict2items }}"
    for good in ("A" * 32, "abc_DEF-123" * 4):
        assert re.match(TOKEN_RE, good)
    for bad in ("short", "x" * 31, "has space " * 4, "[apply] created podman secret x" * 2):
        assert not re.match(TOKEN_RE, bad)
    for play in ("deploy.yml", "preflight.yml"):
        doc = yaml.safe_load((ANSIBLE / play).read_text())[0]
        assert "vars/agi_tokens.yml" in doc["vars_files"], play
        tasks_ = doc.get("pre_tasks", []) + doc.get("tasks", [])
        assert any(t.get("ansible.builtin.include_tasks") == "tasks/assert_agi_tokens.yml"
                   for t in tasks_), play


def test_deploy_registers_token_secrets_and_image_is_configurable():
    doc = yaml.safe_load((ANSIBLE / "deploy.yml").read_text())[0]
    assert doc["vars"]["agi_image"] == (
        "{{ lookup('env', 'ALT_AGI_IMAGE') | default('ghcr.io/rrbanda/alt-agi:latest', true) }}"
    )
    reg = next(t for t in doc["tasks"]
               if t.get("name") == "Register scoped alt-agi token secrets from vault")
    assert reg["containers.podman.podman_secret"]["name"] == "alt-agi-token-{{ item.key }}"
    assert reg["no_log"] is True
    apply_sh = (ROOT / "kube" / "apply.sh").read_text()
    assert 'AGI_IMAGE="${ALT_AGI_IMAGE:-ghcr.io/rrbanda/alt-agi:latest}"' in apply_sh


def test_preflight_resolves_every_deploy_image_before_teardown():
    pre = yaml.safe_load((ANSIBLE / "preflight.yml").read_text())[0]
    dep = yaml.safe_load((ANSIBLE / "deploy.yml").read_text())[0]
    for k in ("paper_image", "reader_image", "agi_image"):
        assert pre["vars"][k] == dep["vars"][k], k
    task = next(t for t in pre["tasks"]
                if t.get("name") == "Assert every image reference resolves in its registry")
    assert task["loop"] == ["{{ paper_image }}", "{{ reader_image }}", "{{ agi_image }}"]
    assert "skopeo inspect" in task["ansible.builtin.shell"]
    wf = yaml.safe_load(WORKFLOW.read_text())
    steps = wf["jobs"]["deploy"]["steps"]
    names = [s.get("name", "") for s in steps]
    pre_idx = names.index("Ansible: Preflight (vault tokens present, images resolvable)")
    assert names.index("Resolve paper image digest") < pre_idx
    assert "paper_image=$PAPER_IMAGE" in steps[pre_idx]["run"]


def test_apply_sh_secrets_file_is_private_and_paper_url_hardcoded():
    src = (ROOT / "kube" / "apply.sh").read_text()
    assert "/tmp/altoguarda_secrets.yaml" not in src           # no fixed, guessable path
    assert 'SECRETS_FILE=$(umask 077; mktemp' in src
    assert "trap 'rm -f \"$SECRETS_FILE\"' EXIT" in src
    assert "D.get('ALPACA_BASE_URL'" not in src                  # never inherited from shell
    assert "'ALPACA_BASE_URL':'https://paper-api.alpaca.markets'" in src


def test_ansible_secrets_file_removed_even_on_failure():
    doc = yaml.safe_load((ANSIBLE / "deploy.yml").read_text())[0]
    blk = next(t for t in doc["tasks"]
               if t.get("name") == "Apply kube secrets (temp file always removed)")
    assert [t["name"] for t in blk["always"]] == ["Remove secrets temp file"]
    assert all(t.get("no_log") for t in blk["block"])


# ── workflow ────────────────────────────────────────────────────────────────


def test_workflow_guard_gates_every_step_and_never_cancels_mid_deploy():
    wf = yaml.safe_load(WORKFLOW.read_text())
    on = wf.get("on", wf.get(True))  # PyYAML parses bare `on` as True
    assert on["workflow_dispatch"]["inputs"]["force"]["default"] is False
    assert wf["concurrency"]["cancel-in-progress"] is False
    steps = wf["jobs"]["deploy"]["steps"]
    guard_idx = next(i for i, s in enumerate(steps) if s.get("id") == "window")
    assert "deploy_window_guard.py" in steps[guard_idx]["run"]
    for s in steps[guard_idx + 1:]:
        if s.get("name") == "Remove vault password temp file":
            continue
        assert "steps.window.outputs.proceed == 'true'" in s.get("if", ""), s.get("name")
    names = [s.get("name", "") for s in steps]
    assert names.index("Ansible: Preflight (vault tokens present, images resolvable)") < next(
        i for i, n in enumerate(names) if n.startswith("Ansible: Teardown"))


# ── market-hours guard ──────────────────────────────────────────────────────


def _guard():
    spec = importlib.util.spec_from_file_location(
        "deploy_window_guard", ROOT / "scripts" / "deploy_window_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


@pytest.mark.parametrize("when,event,force,proceed", [
    ("2026-12-16 07:29", "workflow_run", None, True),          # Wed, before worker premarket work
    ("2026-12-16 07:30", "workflow_run", None, False),         # window opens (premarket session starts ~08:00)
    ("2026-12-16 08:30", "workflow_run", None, False),         # premarket scan/universe in progress
    ("2026-12-16 12:00", "workflow_run", "true", False),       # push can never force
    ("2026-12-16 12:00", "workflow_dispatch", "false", False),
    ("2026-12-16 12:00", "workflow_dispatch", "true", True),   # explicit force
    ("2026-12-16 16:15", "workflow_run", None, False),         # inclusive end
    ("2026-12-16 16:16", "workflow_run", None, True),
    ("2026-12-19 12:00", "workflow_run", None, True),          # Saturday
    ("2026-07-15 10:00", "workflow_run", None, False),         # EDT
])
def test_guard_decision(when, event, force, proceed):
    g = _guard()
    now = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=ET)
    ok, reason = g.decide(now, event, force)
    assert ok is proceed, reason


def test_guard_writes_output(tmp_path, monkeypatch):
    g = _guard()
    out, summ = tmp_path / "out", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summ))
    monkeypatch.setenv("DEPLOY_EVENT", "workflow_run")
    monkeypatch.setattr(g, "datetime", type("D", (), {
        "now": staticmethod(lambda tz=None: datetime(2026, 12, 16, 11, 0, tzinfo=ET))}))
    assert g.main() == 0
    assert out.read_text() == "proceed=false\n"
    assert "Deploy skipped" in summ.read_text()


def test_alt_agi_liveness_probe_does_not_need_curl():
    """podman kube play runs httpGet probes as `curl` inside the container; the hardened
    alt-agi image ships no curl, so the probe must be an exec using the image's Python."""
    doc = next(d for d in yaml.safe_load_all((ROOT / "kube" / "agi.yaml").read_text())
               if d and d.get("kind") == "Pod")
    probe = doc["spec"]["containers"][0]["livenessProbe"]
    assert "httpGet" not in probe
    cmd = probe["exec"]["command"]
    assert cmd[0] == "python" and "urllib.request" in cmd[-1] and "/health" in cmd[-1]
    assert probe["timeoutSeconds"] >= 5
