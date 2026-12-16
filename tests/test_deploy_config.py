"""Deploy configuration: ansible/deploy.yml is the single, idempotent deploy path.

Renders ansible/templates/kube-secrets.yml.j2 with dummy vault values (Ansible's
``hash`` and ``to_json`` filters are re-implemented here), parses the playbooks, checks
the properties that keep deploys safe and idempotent, and the market-hours guard.
No ansible, podman or vault needed.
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

# These are repository-level checks of the deploy configuration (kube/, ansible/).
# The paper-release signer runs the suite inside the built image, which intentionally
# ships neither directory unless mounted — skip there rather than fail.
pytestmark = pytest.mark.skipif(
    not (ANSIBLE.is_dir() and (ROOT / "kube").is_dir()),
    reason="deploy configuration (kube/, ansible/) is not part of the runtime image",
)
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


# ── playbooks ───────────────────────────────────────────────────────────────


def _play(name: str) -> dict:
    return yaml.safe_load((ANSIBLE / name).read_text())[0]


def _all_tasks(doc: dict) -> list[dict]:
    return doc.get("pre_tasks", []) + doc.get("tasks", [])


def _task(doc: dict, name: str) -> dict:
    return next(t for t in _all_tasks(doc) if t.get("name") == name)


@pytest.mark.parametrize("path", sorted(
    [*ANSIBLE.glob("*.yml"), *ANSIBLE.glob("vars/*.yml"), *ANSIBLE.glob("tasks/*.yml")],
    key=str), ids=lambda p: str(p.relative_to(ROOT)))
def test_yaml_parses(path):
    if path.name == "secrets.yml":
        pytest.skip("ansible-vault encrypted")
    assert yaml.safe_load(path.read_text()) is not None


def test_vault_file_is_encrypted():
    assert (ANSIBLE / "vault" / "secrets.yml").read_text().startswith("$ANSIBLE_VAULT;1.1;AES256")


def test_single_deploy_path():
    """One way to deploy: ansible/deploy.yml (stop: ansible/down.yml). No shell deploy
    script, no teardown-first playbooks, no CI workflow that deploys."""
    for gone in ("kube/apply.sh", "ansible/teardown.yml", "ansible/preflight.yml",
                 "ansible/setup.yml", ".github/workflows/mac-deploy.yml"):
        assert not (ROOT / gone).exists(), gone
    for wf in (ROOT / ".github" / "workflows").glob("*.y*ml"):
        text = wf.read_text()
        assert "ansible-playbook" not in text and "kube play" not in text, wf.name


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
    doc = _play("deploy.yml")
    assert "vars/agi_tokens.yml" in doc["vars_files"]
    assert any(t.get("ansible.builtin.include_tasks") == "tasks/assert_agi_tokens.yml"
               for t in doc["pre_tasks"])


def test_preflight_runs_before_any_change():
    """Market-hours guard first; pinned-image, vault and pull checks all in pre_tasks,
    so a failure leaves the running stack untouched."""
    doc = _play("deploy.yml")
    pre = [t["name"] for t in doc["pre_tasks"]]
    assert pre[0].startswith("Refuse to deploy during market hours")
    assert "deploy_window_guard.py" in str(doc["pre_tasks"][0]["ansible.builtin.command"])
    for name in ("Require pinned images", "Assert scoped alt-agi tokens are defined in the vault",
                 "Pull images (no-op when the pinned digest is already present)",
                 "Check alt-agi-data is writable by uid 999"):
        assert name in pre, name
    # nothing that mutates pods/secrets/networks lives in pre_tasks
    for t in doc["pre_tasks"]:
        for mod in ("containers.podman.podman_secret", "containers.podman.podman_network",
                    "containers.podman.podman_volume"):
            assert mod not in t, t["name"]


def test_images_must_be_pinned_by_digest():
    doc = _play("deploy.yml")
    assert doc["vars"]["paper_image"] == "" and doc["vars"]["agi_image"] == ""
    digest_re = doc["vars"]["digest_re"]
    good = "ghcr.io/rrbanda/alt-backend-paper@sha256:" + "a" * 64
    assert re.match(digest_re, good)
    for bad in ("ghcr.io/rrbanda/alt-backend-paper:latest",
                "ghcr.io/rrbanda/alt-agi@sha256:abc", ""):
        assert not re.match(digest_re, bad), bad
    that = _task(doc, "Require pinned images")["ansible.builtin.assert"]["that"]
    assert "paper_image is match(digest_re)" in that
    assert any("agi_image is match(digest_re)" in c for c in that)


def test_converge_is_idempotent_by_construction():
    doc = _play("deploy.yml")
    tasks = _all_tasks(doc)
    for t in tasks:
        sec = t.get("containers.podman.podman_secret")
        if sec:
            assert sec.get("force") is False, t["name"]      # data compare, no recreate
            assert t.get("no_log") is True, t["name"]
        img = t.get("containers.podman.podman_image")
        if img:
            assert img.get("force") is False, t["name"]      # pull only if missing
        assert "ignore_errors" not in t, t["name"]
    plays = [t for t in tasks if "kube play" in str(t.get("ansible.builtin.command", ""))]
    assert {t["name"] for t in plays} == {
        "Recreate alt-agi pod", "Recreate db pod", "Recreate service pods"}
    for t in plays:
        assert str(t["when"]).startswith("recreate_"), t["name"]
        assert "--replace" in t["ansible.builtin.command"]["cmd"]
    # pod secrets rendered in memory, never written to disk
    assert not any("ansible.builtin.template" in t for t in tasks)   # no template module
    render = _task(doc, "Render pod secrets from the vault")
    assert render["no_log"] is True
    assert "from_yaml_all" in render["ansible.builtin.set_fact"]["pod_secret_docs"]


def test_recreate_decisions_cover_files_secrets_and_liveness():
    doc = _play("deploy.yml")
    agi_db = _task(doc, "Decide which pod groups to recreate (cont.)")["ansible.builtin.set_fact"]
    svc = _task(doc, "Decide which pod groups to recreate (services follow a db restart)")[
        "ansible.builtin.set_fact"]
    agi, db, services = agi_db["recreate_agi"], agi_db["recreate_db"], svc["recreate_services"]
    assert "file_changed.agi" in agi and "'alt-agi' not in running" in agi
    assert "group_secrets.agi" in agi
    assert "file_changed.db" in db and "'db' not in running" in db
    assert "recreate_db" in services and "file_changed.services" in services
    gs = doc["vars"]["group_secrets"]
    rendered = {d["metadata"]["name"] for d in _render(_vault())}
    assert set(gs["agi"]) | set(gs["db"]) | set(gs["services"]) == rendered


def test_volume_cleanup_never_touches_named_volumes():
    doc = _play("deploy.yml")
    t = _task(doc, "Remove dangling anonymous volumes")
    assert "select('match', '^[0-9a-f]{64}$')" in t["loop"]
    find = _task(doc, "Find dangling anonymous volumes")
    assert "dangling=true" in find["ansible.builtin.command"]["cmd"]
    down = _play("down.yml")
    assert "podman_volume" not in str(down) and "volume rm" not in str(down.get("tasks"))


def test_deploy_asserts_pinned_images_running():
    doc = _play("deploy.yml")
    that = _task(doc, "Assert pods run the pinned images")["ansible.builtin.assert"]["that"]
    assert any("orb-worker-orb-worker" in c and "paper_image" in c for c in that)
    assert any("alt-agi-alt-agi" in c and "agi_image" in c for c in that)


def test_down_is_guarded_and_keeps_data():
    down = _play("down.yml")
    assert down["tasks"][0]["name"].startswith("Refuse to stop the stack during market hours")
    assert set(down["vars"]["stack_pods"]) == set(_play("deploy.yml")["vars"]["stack_pods"])


# ── market-hours guard ──────────────────────────────────────────────────────


def _guard():
    spec = importlib.util.spec_from_file_location(
        "deploy_window_guard", ROOT / "scripts" / "deploy_window_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


@pytest.mark.parametrize("when,force,proceed", [
    ("2026-12-16 07:29", False, True),    # Wed, before worker premarket work
    ("2026-12-16 07:30", False, False),   # window opens (premarket session starts ~08:00)
    ("2026-12-16 08:30", False, False),   # premarket scan/universe in progress
    ("2026-12-16 12:00", False, False),
    ("2026-12-16 12:00", True, True),     # explicit force
    ("2026-12-16 16:15", False, False),   # inclusive end
    ("2026-12-16 16:16", False, True),
    ("2026-12-19 12:00", False, True),    # Saturday
    ("2026-07-15 10:00", False, False),   # EDT
])
def test_guard_decision(when, force, proceed):
    g = _guard()
    now = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=ET)
    ok, reason = g.decide(now, force)
    assert ok is proceed, reason


def test_guard_exit_codes(monkeypatch):
    g = _guard()
    monkeypatch.setattr(g, "datetime", type("D", (), {
        "now": staticmethod(lambda tz=None: datetime(2026, 12, 16, 11, 0, tzinfo=ET))}))
    assert g.main([]) == 1            # refused inside the window
    assert g.main(["--force"]) == 0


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
