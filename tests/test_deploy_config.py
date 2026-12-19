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
import os
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

jinja2 = pytest.importorskip("jinja2")

ROOT = Path(__file__).resolve().parents[1]
ANSIBLE = ROOT / "ansible"

# These are repository-level checks of the deploy configuration (kube/, ansible/, ops/).
# The paper-release signer runs the suite inside the built image, which ships only part
# of these trees (e.g. ops/ without ops/DEPLOYMENT.md) — skip there rather than fail.
# Require every file the checks read, not just the directories.
_DEPLOY_FILES = (ROOT / "ops" / "DEPLOYMENT.md", ANSIBLE / "vault" / "README.md",
                 ROOT / "kube" / "README.md")
pytestmark = pytest.mark.skipif(
    not (ANSIBLE.is_dir() and (ROOT / "kube").is_dir() and (ROOT / "ops").is_dir()
         and all(f.is_file() for f in _DEPLOY_FILES)),
    reason="deploy configuration (kube/, ansible/, ops/ docs) is not part of the runtime image",
)
ET = ZoneInfo("America/New_York")
TOKEN_RE = r"^[A-Za-z0-9_-]{32,}$"

EXPECTED_SCOPES = {
    "pipeline": ["write"], "orb-worker": ["write"], "api": ["read"], "reader": ["read"],
    "alt-ui": ["read"], "hermes": ["write"], "operator": ["admin"],
    "issue-filer": ["write"], "experiment-runner": ["write"], "experiment-promoter": ["write"],
    "monitoring": ["write"],   # scrape /metrics + post /v1/ops/alerts/webhook (alt-agi confines it)
    "db-maintenance": ["write"],  # posts backup/retention failures to /v1/ops/alerts/worker
}
# Least privilege: every account-scoped machine principal (incl. pipeline) is limited to
# the paper environment. Unrestricted (no "environments" key): the human operator and the
# experiment-loop principals (experiments are research data, not account-scoped).
EXPECTED_ENVIRONMENTS = {
    "pipeline": ["paper"], "orb-worker": ["paper"], "api": ["paper"], "reader": ["paper"],
    "alt-ui": ["paper"], "hermes": ["paper"], "issue-filer": ["paper"], "monitoring": ["paper"],
    "db-maintenance": ["paper"],
}
# Host-side clients (launchd jobs, not pods): digest in ALT_AGI_API_TOKENS, plaintext only
# in a 0600 host env file written by deploy.yml.
HOST_CLIENTS = ("issue-filer", "experiment-runner", "experiment-promoter")


def _vault() -> dict[str, str]:
    v = {
        "vault_db_admin_password": "db-admin-pw",
        "vault_executor_db_password": "exec-pw",
        "vault_reader_db_password": "reader-pw",
        "vault_alpaca_key_id": "AKDUMMY",
        "vault_alpaca_secret_key": "secretdummy",
        "vault_alpaca_account_number": "PA000000",
        "vault_agent_api_key": "reader-inbound-key-" + "k" * 24,
        "vault_hermes_api_server_key": "hermes-gateway-key-" + "h" * 24,
        "vault_llm_base_url": "https://llm.example.invalid/v1",
        "vault_llm_model": "some-org/some-model",
        "vault_llm_api_key": 'sk-"quoted"\\key: with# chars',
        "vault_desk_assertion_secret": "desk-assertion-key-" + "d" * 32,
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
    # like Ansible's: an undefined (missing vault) variable is an error, not "null"
    env.filters["to_json"] = lambda v: str(v) if isinstance(v, jinja2.Undefined) else json.dumps(v)
    env.filters["b64encode"] = lambda v: __import__("base64").b64encode(str(v).encode()).decode()
    out = env.get_template("kube-secrets.yml.j2").render(**vault)
    return [d for d in yaml.safe_load_all(out) if d]


def _by_name(docs: list[dict]) -> dict[str, dict[str, str]]:
    return {d["metadata"]["name"]: d["stringData"] for d in docs}


# ── template ────────────────────────────────────────────────────────────────


def test_template_renders_pod_secrets_with_scoped_tokens():
    vault = _vault()
    secrets = _by_name(_render(vault))
    assert set(secrets) == {
        "altoguarda-db-env", "altoguarda-api-env", "altoguarda-worker-env",
        "altoguarda-reader-env", "altoguarda-pgpassword-env", "altoguarda-agi-runtime-env",
        "altoguarda-backup-env", "altoguarda-alerting",       # optional; empty by default
        "ghcr-pull",                                          # k8s image pull secret
        "altoguarda-hermes-env",
        "altoguarda-monitoring-env",                          # prometheus + alertmanager
        "altoguarda-maintenance-env",                         # db-maintenance alert bearer
        "altoguarda-ui-env",                                  # alt-ui runtime keys
    }
    assert secrets["altoguarda-backup-env"]["BACKUP_S3_BUCKET"] == ""   # disabled by default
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


def test_hermes_secret_comes_from_the_vault_only():
    vault = _vault()
    secrets = _by_name(_render(vault))
    hermes = secrets["altoguarda-hermes-env"]
    assert hermes == {
        "API_SERVER_KEY": vault["vault_hermes_api_server_key"],
        "LLM_BASE_URL": vault["vault_llm_base_url"],
        "LLM_MODEL": vault["vault_llm_model"],
        "LLM_API_KEY": vault["vault_llm_api_key"],          # survives quoting intact
        "ALT_AGI_HERMES_TOKEN": vault["vault_alt_agi_token_hermes"],
    }
    # alt-agi presents the same gateway key Hermes expects
    rt = secrets["altoguarda-agi-runtime-env"]
    assert rt["ALT_AGI_AGENT_API_KEY"] == vault["vault_hermes_api_server_key"]
    # the gateway key is not an alt-agi principal token, and no admin token reaches Hermes
    assert hermes["API_SERVER_KEY"] not in rt["ALT_AGI_API_TOKENS"]
    assert vault["vault_alt_agi_token_operator"] not in hermes.values()
    # every value is a vault variable: no literal in the template for this document
    tpl = (ANSIBLE / "templates" / "kube-secrets.yml.j2").read_text()
    doc = tpl.split("name: altoguarda-hermes-env", 1)[1]
    for line in doc.splitlines():
        if re.match(r"^  [A-Z_]+:", line):
            assert "{{ vault_" in line, line


@pytest.mark.parametrize("var", ["vault_hermes_api_server_key", "vault_llm_base_url",
                                 "vault_llm_model", "vault_llm_api_key"])
def test_template_fails_when_a_hermes_var_is_missing(var):
    vault = _vault()
    del vault[var]
    with pytest.raises(jinja2.UndefinedError):
        _render(vault)


def test_hermes_vault_vars_validated_in_preflight():
    tasks = yaml.safe_load((ANSIBLE / "tasks" / "assert_hermes_vault.yml").read_text())
    t = tasks[0]
    checked = {i["var"]: i["re"] for i in t["loop"]}
    assert checked["vault_hermes_api_server_key"] == TOKEN_RE   # >= Hermes' 16-char minimum
    assert set(checked) == {"vault_hermes_api_server_key", "vault_llm_base_url",
                            "vault_llm_model", "vault_llm_api_key"}
    assert re.match(checked["vault_llm_base_url"], "https://llm.example/v1")
    assert not re.match(checked["vault_llm_base_url"], "llm.example")
    assert t["loop_control"]["label"] == "{{ item.var }}"     # names only, never values
    assert "item.var" in t["ansible.builtin.assert"]["fail_msg"]
    assert "lookup('vars', item.var" not in t["ansible.builtin.assert"]["fail_msg"]
    pre = _play("deploy.yml")["pre_tasks"]
    assert any(x.get("ansible.builtin.include_tasks") == "tasks/assert_hermes_vault.yml"
               for x in pre)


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
                 "Check alt-agi-data is writable by uid 999",
                 "Assert Hermes credentials are defined in the vault"):
        assert name in pre, name
    # nothing that mutates pods/secrets/networks lives in pre_tasks
    for t in doc["pre_tasks"]:
        for mod in ("containers.podman.podman_secret", "containers.podman.podman_network",
                    "containers.podman.podman_volume"):
            assert mod not in t, t["name"]


def test_images_must_be_pinned_by_digest():
    doc = _play("deploy.yml")
    assert doc["vars"]["paper_image"] == "" and doc["vars"]["agi_image"] == ""
    assert doc["vars"]["reader_image"] == ""        # reader pinned like the others
    assert doc["vars"]["hermes_image"] == ""
    digest_re = doc["vars"]["digest_re"]
    good = "ghcr.io/rrbanda/alt-backend-paper@sha256:" + "a" * 64
    assert re.match(digest_re, good)
    for bad in ("ghcr.io/rrbanda/alt-backend-paper:latest",
                "ghcr.io/rrbanda/alt-agi@sha256:abc", ""):
        assert not re.match(digest_re, bad), bad
    that = _task(doc, "Require pinned images")["ansible.builtin.assert"]["that"]
    assert "paper_image is match(digest_re)" in that
    assert "reader_image is match(digest_re)" in that
    assert any("agi_image is match(digest_re)" in c for c in that)
    assert "hermes_image is match(digest_re)" in that          # no localhost/ or tag escape
    assert re.match(digest_re, "docker.io/nousresearch/hermes-agent@sha256:" + "0" * 64)
    assert not re.match(digest_re, "docker.io/nousresearch/hermes-agent:stable")
    pull = _task(doc, "Pull images (no-op when the pinned digest is already present)")
    assert "hermes_image" in pull["loop"]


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
    plays = [t for t in tasks if "kube-play.j2" in str(t.get("ansible.builtin.command", ""))]
    assert {t["name"] for t in plays} == {
        "Recreate alt-agi", "Recreate db",
        "Recreate api (runs migrations in its setup-db init container)",
        "Recreate orb-worker and alt-backend-reader", "Recreate db-maintenance",
        "Recreate hermes", "Recreate alertmanager and prometheus", "Recreate alt-ui"}
    # every pod in the stack has a recreate task (a pod without one is rendered but never started)
    played = set()
    for t in plays:
        played |= set(t.get("loop") or [])
        played |= set(re.findall(r"'pod': '([a-z-]+)'", t["ansible.builtin.command"]["cmd"]))
        played |= set(re.findall(r"'([a-z-]+)' in recreate", str(t.get("when", ""))))
    assert set(doc["vars"]["stack_pods"]) <= played, set(doc["vars"]["stack_pods"]) - played
    for t in plays:
        assert "in recreate" in str(t["when"]), t["name"]   # only when the plan says so
    # pod secrets rendered in memory, never written to disk
    assert not any("ansible.builtin.template" in t for t in tasks)   # no template module
    render = _task(doc, "Render pod secrets from the vault")
    assert render["no_log"] is True
    assert "from_yaml_all" in render["ansible.builtin.set_fact"]["pod_secret_docs"]


def test_rendering_is_normalized_and_per_pod():
    """Comment/format edits must not restart pods; one pod's change must not restart another."""
    doc = _play("deploy.yml")
    for name in ("Render configmaps", "Render pod manifests"):
        assert "to_nice_yaml" in _task(doc, name)["ansible.builtin.copy"]["content"], name
    build = _task(doc, "Build per-pod specs")["ansible.builtin.set_fact"]["pod_specs"]
    assert "from_yaml_all" in build and "d.kind == 'Pod'" in build
    units = {u["name"]: u for u in doc["vars"]["units"]}
    assert units["services"]["split"] is True
    assert set(units) == {"alt-agi", "db", "services", "db-maintenance", "hermes",
                          "alertmanager", "prometheus", "alt-ui"}
    assert units["hermes"]["networks"] == ["intelligence-bridge"]     # bridge only
    assert units["hermes"]["configmap"] == "hermes-configmap.yaml"
    assert "replace('HERMES_IMAGE_PLACEHOLDER', hermes_image)" in build
    svc_text = (ROOT / "kube" / "services.yaml").read_text()
    svc_pods = [d["metadata"]["name"] for d in yaml.safe_load_all(svc_text)
                if d and d.get("kind") == "Pod"]
    assert sorted(svc_pods) == sorted(doc["vars"]["db_clients"])


def test_kube_play_template_renders_one_pod():
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ANSIBLE / "templates")))
    specs = [{"name": "api", "configmap": "configmap.yaml", "networks": ["a", "b"], "docs": []},
             {"name": "db-maintenance", "configmap": "", "networks": ["a"], "docs": []}]
    t = env.get_template("kube-play.j2")
    assert t.render(pod_specs=specs, pod="api", state_dir="/s").strip() == (
        "podman kube play --replace /s/api.yaml --configmap /s/configmap.yaml"
        " --network a --network b")
    assert t.render(pod_specs=specs, pod="db-maintenance", state_dir="/s").strip() == (
        "podman kube play --replace /s/db-maintenance.yaml --network a")


def test_recreate_decision_covers_files_configmaps_secrets_liveness_and_db_clients():
    doc = _play("deploy.yml")
    decide = _task(doc, "Decide which pods to recreate")["ansible.builtin.set_fact"]["recreate"]
    for needle in ("changed_files", "changed_cms", "changed_secrets", "not in running_now",
                   "regex_findall('altoguarda-[a-z]+(?:-[a-z]+)*-env')", "db_clients",
                   "force_recreate", "agi_clients"):
        assert needle in decide, needle
    assert doc["vars"]["agi_clients"] == ["hermes"]   # alt-agi restart → re-discover MCP tools
    # the secretKeyRef regex finds every pod secret the manifests reference
    manifests = ("agi.yaml", "db.yaml", "services.yaml", "maintenance.yaml", "hermes.yaml",
                 "prometheus.yaml", "alertmanager.yaml", "ui.yaml")
    text = "".join((ROOT / "kube" / f).read_text() for f in manifests)
    refs = set(re.findall(r"altoguarda-[a-z]+(?:-[a-z]+)*-env", text))
    rendered = {d["metadata"]["name"] for d in _render(_vault())}
    assert refs <= rendered
    # only the Kubernetes-only optional secrets are unreferenced by the podman pods
    # (altoguarda-backup-env is used by the db-maintenance offsite sidecar)
    assert rendered - refs == {"altoguarda-alerting", "ghcr-pull"}


def test_backup_precedes_db_change_and_migrations():
    doc = _play("deploy.yml")
    names = [t["name"] for t in doc["tasks"]]
    b = names.index("Pre-deploy database backup")
    assert b < names.index("Recreate db")
    assert b < names.index("Recreate api (runs migrations in its setup-db init container)")
    t = doc["tasks"][b]
    assert "'db' in recreate or 'api' in recreate" in t["when"]
    assert "pg_restore --list" in t["ansible.builtin.shell"]["cmd"]      # dump is verified
    assert "Assert a database backup succeeded within the last 26 hours" in names


def test_maintenance_pod_backs_up_and_runs_retention():
    pod = next(d for d in yaml.safe_load_all((ROOT / "kube" / "maintenance.yaml").read_text())
               if d and d.get("kind") == "Pod")
    script = pod["spec"]["containers"][0]["command"][-1]
    assert "pg_dump -Fc" in script and "pg_restore --list" in script and "LAST_SUCCESS" in script
    assert "orb_archive_old_sessions($RETENTION_DAYS)" in script
    assert pod["spec"]["volumes"][0]["hostPath"]["path"] == "BACKUP_DIR_PLACEHOLDER"
    assert not (ROOT / "kube" / "orb-retention-cronjob.yaml").exists()   # unsupported kind


def test_provenance_verified_in_preflight():
    doc = _play("deploy.yml")
    t = _task(doc, "Verify image provenance")
    assert t in doc["pre_tasks"]
    assert t["ansible.builtin.include_tasks"] == "tasks/verify_provenance.yml"
    checks = {c["image"]: c for c in t["vars"]["provenance_checks"]}
    assert checks["{{ paper_image }}"]["signer"] == "{{ provenance_signer }}"
    assert checks["{{ reader_image }}"]["signer"] == "{{ reader_provenance_signer }}"
    assert doc["vars"]["provenance_signer"].endswith("/.github/workflows/paper-release-signer.yml")
    assert doc["vars"]["reader_provenance_signer"].endswith("/.github/workflows/build-reader.yml")
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "build-reader.yml").read_text())
    steps = wf["jobs"]["build"]["steps"]
    att = next(st for st in steps if st.get("name") == "Attest build provenance")
    assert att["with"]["subject-digest"] == "${{ steps.build.outputs.digest }}"


def test_provenance_tasks_use_temporary_registry_credentials():
    """Reader/alt-agi packages are private: gh needs registry credentials, which must be
    temporary, unlogged and always removed."""
    tasks = yaml.safe_load((ANSIBLE / "tasks" / "verify_provenance.yml").read_text())
    blk = tasks[0]
    creds = next(t for t in blk["block"] if t["name"] == "Registry credentials from the gh login")
    assert creds["no_log"] is True and creds["ansible.builtin.copy"]["mode"] == "0600"
    verify = next(t for t in blk["block"] if t["name"] == "Verify image provenance")
    assert verify["environment"]["DOCKER_CONFIG"] == "{{ ghcr_cfg.path }}"
    assert blk["always"][0]["ansible.builtin.file"]["state"] == "absent"


def test_stack_restarts_after_reboot():
    names = [t["name"] for t in _play("deploy.yml")["tasks"]]
    for n in ("Enable podman-restart.service in the Podman VM (macOS)",
              "Enable podman-restart.service (Linux host)",
              "Start the Podman VM at login (macOS LaunchAgent)"):
        assert n in names, n
    for f in ("agi.yaml", "db.yaml", "services.yaml", "maintenance.yaml", "hermes.yaml",
              "prometheus.yaml", "alertmanager.yaml"):
        for d in yaml.safe_load_all((ROOT / "kube" / f).read_text()):
            if d and d.get("kind") == "Pod":
                assert d["spec"]["restartPolicy"] == "Always", (f, d["metadata"]["name"])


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
    assert any("hermes-hermes" in c and "hermes_image" in c for c in that)


def test_down_is_guarded_and_keeps_data():
    down = _play("down.yml")
    assert down["tasks"][0]["name"].startswith("Refuse to stop the stack during market hours")
    assert set(down["vars"]["stack_pods"]) == set(_play("deploy.yml")["vars"]["stack_pods"])
    assert "db-maintenance" in down["vars"]["stack_pods"]
    order = down["vars"]["stack_pods"]
    # dependants of alt-agi (monitoring, hermes) are removed before it
    assert order[:3] == ["prometheus", "alertmanager", "hermes"]
    assert order[-1] == "alt-agi"
    assert "hermes" in _play("deploy.yml")["vars"]["stack_pods"]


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
    ("2026-12-16 16:15", False, False),   # inclusive end (close + 15 min)
    ("2026-12-16 16:16", False, True),
    ("2026-12-19 12:00", False, True),    # Saturday
    ("2026-07-15 10:00", False, False),   # EDT
    ("2026-12-25 12:00", False, True),    # Christmas — market closed
    ("2026-11-26 12:00", False, True),    # Thanksgiving
    ("2026-04-03 12:00", False, True),    # Good Friday
    ("2026-11-27 13:10", False, False),   # day after Thanksgiving: early close 13:00
    ("2026-11-27 13:16", False, True),    # ... window ends 13:15
    ("2026-12-24 12:00", False, False),   # Christmas Eve (Thu): early close, still open
    ("2026-12-24 13:20", False, True),
])
def test_guard_decision(when, force, proceed):
    g = _guard()
    now = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=ET)
    ok, reason = g.decide(now, force)
    assert ok is proceed, reason


def test_guard_calendar_matches_nyse_2016_2030():
    """Stdlib NYSE rules vs pandas_market_calendars: same trading days and early closes,
    except one-off closures the rules cannot know (the guard then just waits)."""
    mcal = pytest.importorskip("pandas_market_calendars")
    from datetime import date, time

    g = _guard()
    sched = mcal.get_calendar("XNYS").schedule(start_date="2016-01-01", end_date="2030-12-31")
    expected = {ts.date(): ts.tz_convert("America/New_York").time()
                for ts in sched["market_close"]}
    one_off = {date(2018, 12, 5), date(2025, 1, 9)}   # national days of mourning
    d = date(2016, 1, 1)
    while d <= date(2030, 12, 31):
        got = g.market_close_et(d)
        if d in one_off:
            assert got == time(16, 0)                   # unknown closure → treated as open
        else:
            assert got == expected.get(d), d
        d += __import__("datetime").timedelta(days=1)


def test_guard_exit_codes(monkeypatch):
    g = _guard()
    class _FixedNow(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 16, 11, 0, tzinfo=ET)

    monkeypatch.setattr(g, "datetime", _FixedNow)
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


def test_no_pod_uses_httpget_probes():
    """podman kube play runs httpGet probes as `curl` inside the container. Our images do
    not reliably ship curl (alt-agi and the reader do not), which made pods restart every
    ~2.5 min — every probe must be an exec using the image's own interpreter."""
    offenders = []
    for path in sorted((ROOT / "kube").glob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text()):
            if not doc or doc.get("kind") != "Pod":
                continue
            for c in doc["spec"].get("containers", []):
                for probe in ("livenessProbe", "readinessProbe", "startupProbe"):
                    if "httpGet" in (c.get(probe) or {}):
                        offenders.append(f"{path.name}:{c['name']}:{probe}")
    assert offenders == []


# ── Hermes (agent tier) ─────────────────────────────────────────────────────


def _hermes_pod() -> dict:
    return next(d for d in yaml.safe_load_all((ROOT / "kube" / "hermes.yaml").read_text())
                if d and d.get("kind") == "Pod")


def test_hermes_pod_manifest():
    pod = _hermes_pod()
    assert pod["metadata"]["name"] == "hermes"
    c = pod["spec"]["containers"][0]
    assert c["image"] == "HERMES_IMAGE_PLACEHOLDER"
    # `command` would replace the image's s6 entrypoint; only the CMD is set
    assert "command" not in c and c["args"] == ["gateway", "run"]
    env = {e["name"]: e["value"] for e in c["env"]}
    assert env == {"API_SERVER_ENABLED": "true", "API_SERVER_HOST": "0.0.0.0",
                   "API_SERVER_PORT": "8642", "ALT_AGI_MCP_URL": "http://alt-agi:8090/mcp"}
    assert c["envFrom"] == [{"secretRef": {"name": "altoguarda-hermes-env"}}]
    # no secret material inline
    for k in ("API_SERVER_KEY", "LLM_API_KEY", "ALT_AGI_HERMES_TOKEN"):
        assert k not in env
    assert c["resources"]["limits"]["memory"] and c["resources"]["limits"]["cpu"]


def test_hermes_is_never_published_on_the_host():
    text = (ROOT / "kube" / "hermes.yaml").read_text()
    pod = _hermes_pod()
    for c in pod["spec"]["containers"]:
        for p in c.get("ports", []):
            assert "hostPort" not in p and "hostIP" not in p
    assert pod["spec"].get("hostNetwork") is not True
    assert "hostPort:" not in text


def test_hermes_liveness_probe_is_exec_not_http():
    probe = _hermes_pod()["spec"]["containers"][0]["livenessProbe"]
    assert "httpGet" not in probe and "tcpSocket" not in probe
    cmd = probe["exec"]["command"]
    assert cmd[0].endswith("python3") and "127.0.0.1:8642/health" in cmd[-1]
    assert probe["timeoutSeconds"] >= 5


def test_hermes_state_volume_and_profile_mount():
    pod = _hermes_pod()
    c = pod["spec"]["containers"][0]
    mounts = {m["mountPath"]: m for m in c["volumeMounts"]}
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    data = mounts["/opt/data"]
    assert vols[data["name"]]["persistentVolumeClaim"]["claimName"] == "hermes-data"
    prof = mounts["/opt/data/config.yaml"]
    assert prof["subPath"] == "config.yaml" and prof["readOnly"] is True
    assert vols[prof["name"]]["configMap"]["name"] == "altoguarda-hermes-config"
    pvc = next(d for d in yaml.safe_load_all((ROOT / "kube" / "hermes.yaml").read_text())
               if d and d.get("kind") == "PersistentVolumeClaim")
    assert pvc["metadata"]["name"] == "hermes-data"


def test_hermes_profile_configmap():
    cm = yaml.safe_load((ROOT / "kube" / "hermes-configmap.yaml").read_text())
    assert cm["kind"] == "ConfigMap" and cm["metadata"]["name"] == "altoguarda-hermes-config"
    raw = cm["data"]["config.yaml"]
    prof = yaml.safe_load(raw)
    assert "connect_timeout" not in raw                       # deprecated key removed
    assert prof["model"] == {"provider": "openai", "default": "${LLM_MODEL}"}
    assert prof["providers"]["openai"] == {"base_url": "${LLM_BASE_URL}", "key_env": "LLM_API_KEY"}
    disabled = set(prof["agent"]["disabled_toolsets"])
    assert {"skills", "terminal", "code_execution", "file", "browser", "web"} <= disabled
    mcp = prof["mcp_servers"]["altagi"]
    assert mcp["url"] == "${ALT_AGI_MCP_URL}"
    assert mcp["headers"] == {"Authorization": "Bearer ${ALT_AGI_HERMES_TOKEN}"}
    assert prof["memory"]["memory_enabled"] is False


def test_hermes_recreated_after_alt_agi_is_healthy():
    names = [t["name"] for t in _play("deploy.yml")["tasks"]]
    assert names.index("Wait for alt-agi health") < names.index("Recreate hermes")
    assert names.index("Recreate hermes") < names.index("Wait for hermes health")
    # trading pods converge first; an agent problem never delays them
    assert names.index("Wait for reader health") < names.index("Recreate hermes")
    wait = _task(_play("deploy.yml"), "Wait for hermes health")
    exec_ = wait["containers.podman.podman_container_exec"]
    assert exec_["name"] == "hermes-hermes" and "/health" in exec_["argv"][-1]


def test_alt_agi_configmap_enables_the_agent_tier():
    data = yaml.safe_load((ROOT / "kube" / "agi-configmap.yaml").read_text())["data"]
    assert data["ALT_AGI_AGENT_URL"] == "http://hermes:8642"
    assert data["ALT_AGI_MCP_ENABLED"] == "true"
    assert data["ALT_AGI_AGENT_PRINCIPALS"] == "hermes"
    assert data["ALT_AGI_AGENT_REQUIRED"] == "true"
    assert data["ALT_AGI_PIPELINE_ENVIRONMENTS"] == "paper"
    assert "ALT_AGI_AGENT_API_KEY" not in data                 # secret, not configmap


def test_hermes_profile_tool_allowlist_matches_alt_agi_mcp_tools():
    """Mirror of alt-agi agent-profiles/hermes/altagi/config.yaml tools.include (alt-agi
    asserts its copy equals mcp_server TOOL_NAMES). A missing tool means runs that need
    it can never verify (e.g. report_no_op for legitimate no-op runs)."""
    cm = next(d for d in yaml.safe_load_all((ROOT / "kube" / "hermes-configmap.yaml").read_text()) if d)
    profile = yaml.safe_load(cm["data"]["config.yaml"])
    include = profile["mcp_servers"]["altagi"]["tools"]["include"]
    assert len(include) == len(set(include))
    assert set(include) == {
        "get_session_summary", "list_intelligence", "get_intelligence", "list_snapshots",
        "get_snapshot", "get_performance", "get_execution_analytics", "get_portfolio_analytics",
        "list_experiments", "get_experiment", "get_market_data", "calc",
        "publish_advisory_analysis", "publish_session_debrief", "publish_execution_analysis",
        "create_experiment", "publish_experiment_result", "report_no_op",
        "get_experiment_catalog", "get_experiment_proof", "get_intelligence_gate_value",
        "get_lever_registry",
        "propose_lesson",   # alt-agi governed lesson loop (alt-agi #43)
    }
    assert len(include) == 23
    assert "connect_timeout" not in cm["data"]["config.yaml"]
    assert profile["_config_version"] == 59   # Hermes v1.0.5 (hermes_image pin)


def test_hermes_profile_exposes_only_altagi_tools_and_no_local_shell():
    """Live check on the pinned v1.0.5 image: only an explicit api_server allowlist stops
    Hermes from falling back to native toolsets; terminal backend must not be `local`."""
    cm = next(d for d in yaml.safe_load_all((ROOT / "kube" / "hermes-configmap.yaml").read_text()) if d)
    profile = yaml.safe_load(cm["data"]["config.yaml"])
    assert profile["platform_toolsets"] == {"api_server": ["altagi"]}
    assert profile["terminal"]["backend"] != "local"
    disabled = set(profile["agent"]["disabled_toolsets"])
    assert {"terminal", "code_execution", "file", "browser", "web", "skills", "vision", "todo"} <= disabled
    # tools exposed directly, no tool_search/tool_call bridge (string "off", not YAML false)
    assert profile["tools"]["tool_search"]["enabled"] == "off"


# ── autonomy loop: host-side principals + configmap ─────────────────────────


def _tok(vault: dict[str, str], name: str) -> str:
    return vault[f"vault_alt_agi_token_{name.replace('-', '_')}"]


def test_host_client_tokens_reach_pods_only_as_digests():
    vault = _vault()
    secrets = _by_name(_render(vault))
    principals = {p["name"]: p for p in json.loads(
        secrets["altoguarda-agi-runtime-env"]["ALT_AGI_API_TOKENS"])}
    for name in HOST_CLIENTS:
        raw = _tok(vault, name)
        assert principals[name]["token_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
        assert principals[name]["scopes"] == ["write"]
        for secret, data in secrets.items():          # no plaintext in any pod secret
            assert all(raw not in str(v) for v in data.values()), (name, secret)
    assert principals["issue-filer"]["environments"] == ["paper"]
    assert "environments" not in principals["experiment-runner"]
    assert "environments" not in principals["experiment-promoter"]
    # never an agent or a deterministic producer
    rt = secrets["altoguarda-agi-runtime-env"]
    assert rt["ALT_AGI_DETERMINISTIC_PRODUCERS"] == "pipeline"


@pytest.mark.parametrize("name", HOST_CLIENTS)
def test_template_fails_when_a_host_client_token_is_missing(name):
    vault = _vault()
    del vault[f"vault_alt_agi_token_{name.replace('-', '_')}"]
    with pytest.raises(jinja2.UndefinedError):
        _render(vault)


def test_assert_task_covers_host_client_vault_vars():
    token_vars = yaml.safe_load((ANSIBLE / "vars" / "agi_tokens.yml").read_text())["agi_token_vars"]
    for name, var in (("issue-filer", "vault_alt_agi_token_issue_filer"),
                      ("experiment-runner", "vault_alt_agi_token_experiment_runner"),
                      ("experiment-promoter", "vault_alt_agi_token_experiment_promoter")):
        assert token_vars[name] == var
    task = yaml.safe_load((ANSIBLE / "tasks" / "assert_agi_tokens.yml").read_text())[0]
    assert task["loop"] == "{{ agi_token_vars | dict2items }}"   # every entry is asserted
    that = task["ansible.builtin.assert"]["that"]
    assert any(TOKEN_RE in c for c in that)
    readme = (ANSIBLE / "vault" / "README.md").read_text()
    for var in token_vars.values():
        assert f"`{var}`" in readme, var


def _render_host_env(item: dict) -> str:
    doc = _play("deploy.yml")
    task = _task(doc, "Host client env files (alt-agi tokens for launchd jobs)")
    tpl = task["ansible.builtin.copy"]["content"]
    env = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
    return env.from_string(tpl).render(item=item)


def test_host_client_env_files_are_templated_private_and_unlogged():
    doc = _play("deploy.yml")
    vault = _vault()
    files = doc["vars"]["host_client_env_files"]
    assert doc["vars"]["alt_agi_host_url"] == "http://127.0.0.1:8090"
    j = jinja2.Environment(undefined=jinja2.StrictUndefined)
    assert doc["vars"]["altoguarda_api_host_url"] == "http://127.0.0.1:18849"
    ctx = {**vault, "alt_agi_host_url": doc["vars"]["alt_agi_host_url"],
           "altoguarda_api_host_url": doc["vars"]["altoguarda_api_host_url"],
           "lookup": lambda kind, key: "/home/op" if (kind, key) == ("env", "HOME") else None}

    def render(v):
        return j.from_string(v).render(**ctx)

    rendered = {render(f["path"]): {k: render(v) for k, v in f["env"].items()} for f in files}
    assert rendered == {
        "/home/op/.config/alt-backend/experiment-runner.env": {
            "ALT_AGI_EXPERIMENT_RUNNER_TOKEN": _tok(vault, "experiment-runner"),
            "ALT_AGI_EXPERIMENT_PROMOTER_TOKEN": _tok(vault, "experiment-promoter"),
            "ALT_AGI_API_URL": "http://127.0.0.1:8090",
            # account_scale equity pin: api pod GET /api/v1/live/account (AGENT_API_KEY)
            "ALTOGUARDA_API_URL": "http://127.0.0.1:18849",
            "ALTOGUARDA_API_READER_KEY": vault["vault_agent_api_key"],
            # forward-run market data (paper key pair; transport limited to the data host)
            "ALPACA_KEY_ID": vault["vault_alpaca_key_id"],
            "ALPACA_SECRET_KEY": vault["vault_alpaca_secret_key"],
            # drift monitor: SELECT-only reader role via the db pod's loopback port
            "ALTOGUARDA_DRIFT_DATABASE_URL":
                f"postgresql://alt_paper_reader:{vault['vault_reader_db_password']}@127.0.0.1:18855/observer",
        },
        "/home/op/.config/alt-agi/issue-filer.env": {
            "ALT_AGI_ISSUE_FILER_TOKEN": _tok(vault, "issue-filer"),
            "ALT_AGI_URL": "http://127.0.0.1:8090",
        },
    }
    # file content: one KEY=value line per entry, nothing else
    for path, env in rendered.items():
        body = _render_host_env({"path": path, "env": env})
        assert body.splitlines() == [f"{k}={v}" for k, v in env.items()], path

    task = _task(doc, "Host client env files (alt-agi tokens for launchd jobs)")
    assert task["no_log"] is True and task["diff"] is False
    copy = task["ansible.builtin.copy"]
    assert copy["mode"] == "0600"
    assert "force" not in copy                    # default: rewritten only on content change
    assert task["loop_control"]["label"] == "{{ item.path }}"   # path only, never values
    dirs = _task(doc, "Host client config directories")
    assert dirs["ansible.builtin.file"]["mode"] == "0700"
    assert dirs["ansible.builtin.file"]["state"] == "directory"
    # written in tasks (after preflight), not in pre_tasks
    assert task["name"] not in [t["name"] for t in doc["pre_tasks"]]


def test_alt_agi_configmap_autonomy_loop_settings():
    data = yaml.safe_load((ROOT / "kube" / "agi-configmap.yaml").read_text())["data"]
    assert data["ALT_AGI_ISSUE_FILER_PRINCIPALS"] == "issue-filer"
    assert data["ALT_AGI_EXPERIMENT_RUNNER_PRINCIPALS"] == "experiment-runner"
    assert data["ALT_AGI_EXPERIMENT_PROMOTER_PRINCIPALS"] == "experiment-promoter"
    assert data["ALT_AGI_AGENT_AUTO_ESCALATE_SEVERITIES"] == "blocker,high"
    assert data["ALT_AGI_AGENT_AUTO_ESCALATE_ENVIRONMENTS"] == "public"
    assert data["ALT_AGI_AGENT_MAX_ESCALATIONS_PER_DAY"] == "3"
    # unset → alt-agi's default schedule; if ever pinned it must be the full schedule
    if "ALT_AGI_AGENT_SCHEDULE" in data:
        assert data["ALT_AGI_AGENT_SCHEDULE"] == (
            "session-debrief@16:15,regime-review@16:20,catalyst-review@16:25,"
            "pipeline-audit@16:30,strategy-optimization@16:40")
    # configmap principal names are real ALT_AGI_API_TOKENS entries
    names = {p["name"] for p in json.loads(
        _by_name(_render(_vault()))["altoguarda-agi-runtime-env"]["ALT_AGI_API_TOKENS"])}
    for key in ("ALT_AGI_ISSUE_FILER_PRINCIPALS", "ALT_AGI_EXPERIMENT_RUNNER_PRINCIPALS",
                "ALT_AGI_EXPERIMENT_PROMOTER_PRINCIPALS", "ALT_AGI_AGENT_PRINCIPALS"):
        assert set(data[key].split(",")) <= names, key


# Canonical profile in the alt-agi repo: $ALT_AGI_REPO, else a sibling checkout.
_ALT_AGI_PROFILE = (Path(os.environ.get("ALT_AGI_REPO") or ROOT.parent / "alt-agi")
                    / "agent-profiles" / "hermes" / "altagi" / "config.yaml")


@pytest.mark.skipif(not _ALT_AGI_PROFILE.is_file(),
                    reason="alt-agi checkout not found (set ALT_AGI_REPO)")
def test_hermes_configmap_mirrors_alt_agi_profile_exactly():
    cm = next(d for d in yaml.safe_load_all((ROOT / "kube" / "hermes-configmap.yaml").read_text()) if d)
    assert cm["data"]["config.yaml"] == _ALT_AGI_PROFILE.read_text()


def test_alpaca_keys_reach_only_the_runner_host_file_and_existing_pods():
    """The paper key pair goes to the experiment runner's 0600 host env file and to the
    pods that already had it (api, orb-worker) — no other host file and no new pod."""
    doc = _play("deploy.yml")
    files = doc["vars"]["host_client_env_files"]
    holders = [f["path"] for f in files
               if any("vault_alpaca" in str(v) for v in f["env"].values())]
    assert holders == ["{{ lookup('env', 'HOME') }}/.config/alt-backend/experiment-runner.env"]
    tpl = (ANSIBLE / "templates" / "kube-secrets.yml.j2").read_text()
    secrets_with_key, current = set(), None
    for line in tpl.splitlines():
        if line.strip().startswith("name:"):
            current = line.split(":", 1)[1].strip()
        if "vault_alpaca_key_id" in line or "vault_alpaca_secret_key" in line:
            secrets_with_key.add(current)
    assert secrets_with_key == {"altoguarda-api-env", "altoguarda-worker-env"}, secrets_with_key


# ── monitoring: Prometheus + Alertmanager pods → alt-agi (podman only) ──────

# rrbanda/alt-agi deploy/alerts/alt-agi.rules.yml @ db28e25, vendored verbatim into
# kube/monitoring-configmap.yaml (key alt-agi.rules.yml). To update: copy the new upstream
# file into the ConfigMap and change this pin (and the header note) in the same commit.
ALT_AGI_RULES_SHA256 = "a19994384c35126ac12b8a76e2e4deb1d6c105dce4864b57e9ebc18d6fc150a5"
_ALT_AGI_RULES = (Path(os.environ.get("ALT_AGI_REPO") or ROOT.parent / "alt-agi")
                  / "deploy" / "alerts" / "alt-agi.rules.yml")
MONITORING_PODS = ("prometheus", "alertmanager")


def _pod(file: str) -> dict:
    return next(d for d in yaml.safe_load_all((ROOT / "kube" / file).read_text())
                if d and d.get("kind") == "Pod")


def _monitoring_cm() -> dict[str, str]:
    cm = yaml.safe_load((ROOT / "kube" / "monitoring-configmap.yaml").read_text())
    assert cm["kind"] == "ConfigMap" and cm["metadata"]["name"] == "altoguarda-monitoring-config"
    return cm["data"]


def _mounts(pod: dict) -> tuple[dict, dict]:
    c = pod["spec"]["containers"][0]
    return ({m["mountPath"]: m for m in c["volumeMounts"]},
            {v["name"]: v for v in pod["spec"]["volumes"]})


@pytest.mark.parametrize("name", MONITORING_PODS)
def test_monitoring_pod_manifest(name):
    pod = _pod(f"{name}.yaml")
    assert pod["metadata"]["name"] == name and pod["spec"]["restartPolicy"] == "Always"
    [c] = pod["spec"]["containers"]                      # one container per pod
    assert c["image"] == f"{name.upper()}_IMAGE_PLACEHOLDER"
    assert "command" not in c                            # image entrypoint, our args
    probe = c["livenessProbe"]
    assert set(probe) & {"httpGet", "tcpSocket"} == set()
    cmd = probe["exec"]["command"]
    assert cmd[0] == "wget" and cmd[-1].startswith("http://127.0.0.1:") and "/-/healthy" in cmd[-1]
    sc = c["securityContext"]
    assert sc["readOnlyRootFilesystem"] is True and sc["runAsNonRoot"] is True
    assert sc["allowPrivilegeEscalation"] is False and sc["capabilities"]["drop"] == ["ALL"]
    assert c["resources"]["limits"]["memory"] and c["resources"]["limits"]["cpu"]
    mounts, vols = _mounts(pod)
    data_path = {"prometheus": "/prometheus", "alertmanager": "/alertmanager"}[name]
    assert vols[mounts[data_path]["name"]]["persistentVolumeClaim"]["claimName"] == f"{name}-data"
    cfg = mounts[f"/etc/{name}/config"]
    assert cfg["readOnly"] is True
    assert vols[cfg["name"]]["configMap"]["name"] == "altoguarda-monitoring-config"
    tok = mounts[f"/etc/{name}/secrets"]
    assert tok["readOnly"] is True
    assert vols[tok["name"]]["secret"] == {
        "secretName": "altoguarda-monitoring-env",
        "items": [{"key": "ALT_AGI_MONITORING_TOKEN", "path": "monitoring-token"}]}
    assert pod["spec"].get("hostNetwork") is not True
    pvc = next(d for d in yaml.safe_load_all((ROOT / "kube" / f"{name}.yaml").read_text())
               if d and d.get("kind") == "PersistentVolumeClaim")
    assert pvc["metadata"]["name"] == f"{name}-data"


def test_monitoring_ports_never_leave_loopback():
    am = _pod("alertmanager.yaml")["spec"]["containers"][0]
    assert all("hostPort" not in p and "hostIP" not in p for p in am["ports"])   # internal only
    prom = _pod("prometheus.yaml")["spec"]["containers"][0]
    for p in prom["ports"]:
        if "hostPort" in p:
            assert p["hostIP"] == "127.0.0.1", p
    args = prom["args"]
    assert "--storage.tsdb.retention.time=15d" in args
    # read-only HTTP API: no remote shutdown/reload, no TSDB deletion
    assert not any(a.startswith(("--web.enable-lifecycle", "--web.enable-admin-api")) for a in args)
    assert "--cluster.listen-address=" in am["args"]                              # no HA gossip


def test_monitoring_images_must_be_pinned_by_digest():
    doc = _play("deploy.yml")
    v = doc["vars"]
    assert v["prometheus_image"] == "" and v["alertmanager_image"] == ""
    that = _task(doc, "Require pinned images")["ansible.builtin.assert"]["that"]
    for img in ("prometheus_image", "alertmanager_image"):
        assert f"{img} is match(digest_re)" in that
        assert img in _task(doc, "Pull images (no-op when the pinned digest is already present)")["loop"]
        placeholder = img.replace("_image", "").upper() + "_IMAGE_PLACEHOLDER"
        assert f"replace('{placeholder}', {img})" in (
            _task(doc, "Build per-pod specs")["ansible.builtin.set_fact"]["pod_specs"])
    assert not re.match(v["digest_re"], "docker.io/prom/prometheus:latest")
    running = _task(doc, "Assert pods run the pinned images")["ansible.builtin.assert"]["that"]
    assert any("prometheus-prometheus" in c and "prometheus_image" in c for c in running)
    assert any("alertmanager-alertmanager" in c and "alertmanager_image" in c for c in running)
    # the documented digests are valid pins of the official images
    deployment = (ROOT / "ops" / "DEPLOYMENT.md").read_text()
    for repo in ("docker.io/prom/prometheus", "docker.io/prom/alertmanager"):
        pins = re.findall(re.escape(repo) + r"@sha256:[0-9a-f]{64}", deployment)
        assert pins and all(re.match(v["digest_re"], p) for p in pins), repo


def test_monitoring_units_and_converge_order():
    doc = _play("deploy.yml")
    units = {u["name"]: u for u in doc["vars"]["units"]}
    for name in MONITORING_PODS:
        assert units[name] == {"name": name, "src": f"{name}.yaml",
                               "configmap": "monitoring-configmap.yaml",
                               "networks": ["intelligence-bridge"]}
        assert name in doc["vars"]["stack_pods"]
        assert name not in doc["vars"]["agi_clients"] + doc["vars"]["db_clients"]
    # db-maintenance posts backup failures to alt-agi: it must reach the bridge
    assert "intelligence-bridge" in units["db-maintenance"]["networks"]
    names = [t["name"] for t in doc["tasks"]]
    rec = names.index("Recreate alertmanager and prometheus")
    assert names.index("Wait for alt-agi health") < rec
    assert names.index("Wait for orb-worker metrics (Prometheus scrape target)") < rec  # trading first
    assert rec < names.index("Wait for monitoring health")
    assert _task(doc, "Recreate alertmanager and prometheus")["loop"] == ["alertmanager", "prometheus"]
    wait = _task(doc, "Wait for monitoring health")
    assert wait["containers.podman.podman_container_exec"]["argv"][0] == "wget"
    assert {i["name"] for i in wait["loop"]} == {"prometheus-prometheus", "alertmanager-alertmanager"}
    # the recreate decision sees the token secret through the pods' secretName
    for name in MONITORING_PODS:
        refs = re.findall(r"altoguarda-[a-z]+(?:-[a-z]+)*-env", (ROOT / "kube" / f"{name}.yaml").read_text())
        assert "altoguarda-monitoring-env" in refs


def test_monitoring_token_digest_in_alt_agi_plaintext_only_in_monitoring_secret():
    vault = _vault()
    secrets = _by_name(_render(vault))
    raw = vault["vault_alt_agi_token_monitoring"]
    principals = {p["name"]: p for p in json.loads(
        secrets["altoguarda-agi-runtime-env"]["ALT_AGI_API_TOKENS"])}
    assert principals["monitoring"] == {
        "name": "monitoring", "token_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "scopes": ["write"], "environments": ["paper"]}
    assert secrets["altoguarda-monitoring-env"] == {"ALT_AGI_MONITORING_TOKEN": raw}
    holders = {n for n, d in secrets.items() if any(raw in str(v) for v in d.values())}
    # altoguarda-alerting: the Kubernetes AlertmanagerConfig receiver bearer
    assert holders == {"altoguarda-monitoring-env", "altoguarda-alerting"}
    # no other credential reaches the monitoring pods
    for name, value in vault.items():
        if name != "vault_alt_agi_token_monitoring":
            assert value not in secrets["altoguarda-monitoring-env"].values(), name
    token_vars = yaml.safe_load((ANSIBLE / "vars" / "agi_tokens.yml").read_text())["agi_token_vars"]
    assert token_vars["monitoring"] == "vault_alt_agi_token_monitoring"   # asserted in preflight


def test_template_fails_when_monitoring_token_is_missing():
    vault = _vault()
    del vault["vault_alt_agi_token_monitoring"]
    with pytest.raises(jinja2.UndefinedError):
        _render(vault)


def test_prometheus_config():
    data = _monitoring_cm()
    cfg = yaml.safe_load(data["prometheus.yml"])
    assert cfg["global"]["scrape_interval"] == "30s"
    jobs = {j["job_name"]: j for j in cfg["scrape_configs"]}
    targets = {n: j["static_configs"][0]["targets"] for n, j in jobs.items()}
    assert targets["alt-agi"] == ["alt-agi:8090"]
    assert targets["orb-worker"] == ["orb-worker:9108"]
    assert targets["api"] == ["api:8000"]
    # alt-agi /metrics needs read scope (METRICS_PUBLIC=false): token from the mounted secret,
    # never inline
    assert jobs["alt-agi"]["authorization"] == {
        "type": "Bearer", "credentials_file": "/etc/prometheus/secrets/monitoring-token"}
    assert "credentials" not in str(jobs["alt-agi"]["authorization"]).replace("credentials_file", "")
    for name in ("orb-worker", "api"):                    # anonymous; never sent the token
        assert "authorization" not in jobs[name]
    assert cfg["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"] == ["alertmanager:9093"]
    # every rule file is mounted from the ConfigMap at the path Prometheus reads
    pod = _pod("prometheus.yaml")
    mounts, vols = _mounts(pod)
    items = {i["path"] for i in vols[mounts["/etc/prometheus/config"]["name"]]["configMap"]["items"]}
    assert {f"/etc/prometheus/config/{i}" for i in items} == (
        set(cfg["rule_files"]) | {"/etc/prometheus/config/prometheus.yml"})
    assert all(i in data for i in items)
    args = pod["spec"]["containers"][0]["args"]
    assert "--config.file=/etc/prometheus/config/prometheus.yml" in args


def test_alertmanager_routes_everything_to_alt_agi():
    data = _monitoring_cm()
    cfg = yaml.safe_load(data["alertmanager.yml"])
    route = cfg["route"]
    assert route["receiver"] == "alt-agi" and route["group_by"] == ["alertname"]
    assert route["repeat_interval"] == "4h"
    [recv] = cfg["receivers"]
    [hook] = recv["webhook_configs"]
    assert hook["url"] == "http://alt-agi:8090/v1/ops/alerts/webhook"   # in-network, no host
    assert hook["send_resolved"] is True
    assert hook["http_config"]["authorization"] == {
        "type": "Bearer", "credentials_file": "/etc/alertmanager/secrets/monitoring-token"}
    assert "host.containers.internal" not in data["alertmanager.yml"]
    # Watchdog re-sent well inside alt-agi's 10-minute "monitoring down" window
    [wd] = route["routes"]
    assert wd["matchers"] == ['alertname="Watchdog"'] and wd["receiver"] == "alt-agi"

    def minutes(v: str) -> int:
        return int(v[:-1]) * {"s": 1 / 60, "m": 1, "h": 60}[v[-1]]

    assert minutes(wd["repeat_interval"]) + minutes(wd["group_interval"]) < 10
    items = _pod("alertmanager.yaml")["spec"]["volumes"]
    cm = next(v for v in items if "configMap" in v)["configMap"]["items"]
    assert cm == [{"key": "alertmanager.yml", "path": "alertmanager.yml"}]


def _rule_files() -> dict[str, dict]:
    data = _monitoring_cm()
    return {k: yaml.safe_load(v) for k, v in data.items() if k.endswith(".rules.yml")}


def test_rule_files_parse_and_have_required_fields():
    files = _rule_files()
    assert set(files) == {"alt-agi.rules.yml", "orb-worker.rules.yml", "monitoring.rules.yml"}
    names = []
    for fname, doc in files.items():
        for g in doc["groups"]:
            assert g["name"] and g["rules"], fname
            for r in g["rules"]:
                assert set(r) <= {"alert", "expr", "for", "labels", "annotations",
                                  "keep_firing_for"}, (fname, r)
                assert r["alert"] and r["expr"], (fname, r)
                assert r["labels"]["severity"] in {"critical", "warning", "info", "none"}, r
                assert r["annotations"]["summary"], r
                names.append(r["alert"])
    assert len(names) == len(set(names))                     # no duplicate alert names
    assert len([r for g in files["alt-agi.rules.yml"]["groups"] for r in g["rules"]]) == 24
    wd = next(r for g in files["monitoring.rules.yml"]["groups"] for r in g["rules"]
              if r["alert"] == "Watchdog")
    assert wd["expr"] == "vector(1)" and "for" not in wd    # always firing, immediately


@pytest.mark.skipif(__import__("shutil").which("promtool") is None, reason="promtool not installed")
def test_rule_files_pass_promtool(tmp_path):
    import subprocess
    paths = []
    for k, v in _monitoring_cm().items():
        if k.endswith(".rules.yml"):
            (tmp_path / k).write_text(v)
            paths.append(str(tmp_path / k))
    out = subprocess.run(["promtool", "check", "rules", *paths], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr


def test_vendored_alt_agi_rules_match_the_pinned_copy():
    text = _monitoring_cm()["alt-agi.rules.yml"]
    assert hashlib.sha256(text.encode()).hexdigest() == ALT_AGI_RULES_SHA256
    header = (ROOT / "kube" / "monitoring-configmap.yaml").read_text().split("apiVersion:", 1)[0]
    assert "deploy/alerts/alt-agi.rules.yml" in header and ALT_AGI_RULES_SHA256 in header


@pytest.mark.skipif(not _ALT_AGI_RULES.is_file(), reason="alt-agi checkout not found (set ALT_AGI_REPO)")
def test_vendored_alt_agi_rules_in_sync_with_upstream():
    assert _monitoring_cm()["alt-agi.rules.yml"] == _ALT_AGI_RULES.read_text(), (
        "alt-agi changed its alert rules: re-vendor into kube/monitoring-configmap.yaml "
        "and update ALT_AGI_RULES_SHA256")


def test_orb_worker_rules_are_the_operator_rules_minus_kubernetes_only_groups():
    src = yaml.safe_load((ROOT / "kube" / "k8s" / "components" / "monitoring" / "orb-alerts.yaml")
                         .read_text())
    expected = [g for g in src["spec"]["groups"] if g["name"] != "orb.backup"]
    assert _rule_files()["orb-worker.rules.yml"]["groups"] == expected
    # the dropped group really is Kubernetes-only (kube-state-metrics)
    backup = next(g for g in src["spec"]["groups"] if g["name"] == "orb.backup")
    assert all("kube_" in r["expr"] for r in backup["rules"])


def test_monitoring_pods_are_podman_only():
    spec = importlib.util.spec_from_file_location("gen_k8s", ROOT / "scripts" / "gen_k8s.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    for f in ("prometheus.yaml", "alertmanager.yaml", "monitoring-configmap.yaml"):
        assert f not in mod.SOURCES, f
        assert f in mod.__doc__, f                      # exclusion documented


def test_alert_webhook_guidance_points_at_alt_agi():
    readme = (ANSIBLE / "vault" / "README.md").read_text()
    assert "http://alt-agi:8090/v1/ops/alerts/worker" in readme
    assert "`vault_alt_agi_token_monitoring`" in readme
    for f in ("ops/DEPLOYMENT.md", "ansible/vault/README.md", "kube/README.md"):
        text = (ROOT / f).read_text()
        assert "host.containers.internal" not in text and "osascript" not in text, f


# ── db-maintenance alerts + Kubernetes Alertmanager receiver ────────────────


def _maintenance_pod() -> dict:
    return next(d for d in yaml.safe_load_all((ROOT / "kube" / "maintenance.yaml").read_text())
                if d and d.get("kind") == "Pod")


def test_db_maintenance_alerts_authenticate_as_their_own_principal():
    vault = _vault()
    secrets = _by_name(_render(vault))
    raw = vault["vault_alt_agi_token_db_maintenance"]
    principals = {p["name"]: p for p in json.loads(
        secrets["altoguarda-agi-runtime-env"]["ALT_AGI_API_TOKENS"])}
    assert principals["db-maintenance"] == {
        "name": "db-maintenance", "token_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "scopes": ["write"], "environments": ["paper"]}
    # plaintext only in the db-maintenance pod's secret
    assert secrets["altoguarda-maintenance-env"] == {"ALT_AGI_ALERT_TOKEN": raw}
    holders = {n for n, d in secrets.items() if any(raw in str(v) for v in d.values())}
    assert holders == {"altoguarda-maintenance-env"}

    c = _maintenance_pod()["spec"]["containers"][0]
    script = c["command"][-1]
    assert '--header "Authorization: Bearer $ALT_AGI_ALERT_TOKEN"' in script
    env = {e["name"]: e for e in c["env"]}
    assert env["ALT_AGI_ALERT_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": "altoguarda-maintenance-env", "key": "ALT_AGI_ALERT_TOKEN"}
    assert c["image"] == "docker.io/library/postgres:16-alpine"   # busybox wget: --header

    cm = yaml.safe_load((ROOT / "kube" / "agi-configmap.yaml").read_text())["data"]
    assert cm["ALT_AGI_WORKER_ALERT_PRINCIPALS"].split(",") == ["orb-worker", "db-maintenance"]  # role principals (experiment-promoter) are refused by alt-agi startup
    # not an agent / role principal (alt-agi startup checks reject overlaps)
    assert "db-maintenance" not in cm["ALT_AGI_AGENT_PRINCIPALS"].split(",")
    assert "db-maintenance" not in cm.get("ALT_AGI_MONITORING_PRINCIPALS", "monitoring").split(",")


def test_template_fails_when_db_maintenance_token_is_missing():
    vault = _vault()
    del vault["vault_alt_agi_token_db_maintenance"]
    with pytest.raises(jinja2.UndefinedError):
        _render(vault)


def test_k8s_alertmanager_receiver_is_the_alt_agi_webhook_not_the_worker_url():
    vault = _vault() | {"vault_alert_webhook_url": "http://alt-agi:8090/v1/ops/alerts/worker"}
    secrets = _by_name(_render(vault))
    assert secrets["altoguarda-alerting"]["url"] == ""            # separate var, unset
    assert secrets["altoguarda-alerting"]["token"] == vault["vault_alt_agi_token_monitoring"]
    url = "http://alt-agi.altoguarda.svc:8090/v1/ops/alerts/webhook"
    secrets = _by_name(_render(vault | {"vault_k8s_alertmanager_webhook_url": url}))
    assert secrets["altoguarda-alerting"]["url"] == url
    assert secrets["altoguarda-worker-env"]["ALTOGUARDA_ALERT_WEBHOOK_URL"].endswith("/alerts/worker")
    cfg = yaml.safe_load((ROOT / "kube" / "k8s" / "components" / "monitoring"
                          / "alertmanager-config.yaml").read_text())
    hook = cfg["spec"]["receivers"][0]["webhookConfigs"][0]
    assert hook["urlSecret"] == {"name": "altoguarda-alerting", "key": "url"}
    assert hook["httpConfig"]["authorization"] == {
        "type": "Bearer", "credentials": {"name": "altoguarda-alerting", "key": "token"}}


def test_worker_alert_docs_are_current():
    for f in ("ops/DEPLOYMENT.md", "ansible/vault/README.md"):
        text = (ROOT / f).read_text()
        assert "send no `Authorization`" not in text and "Neither sends an" not in text, f
        assert "vault_alt_agi_token_db_maintenance" in text, f
    dep = (ROOT / "ops" / "DEPLOYMENT.md").read_text()
    assert "Alertmanager API is unauthenticated" in dep
    assert "0a373c9" in dep and "0a373c9" in (ANSIBLE / "deploy.yml").read_text()

def test_db_host_port_is_loopback_only():
    """The drift monitor reaches Postgres from the host; the port must never bind publicly."""
    docs = [d for d in yaml.safe_load_all((ROOT / "kube" / "db.yaml").read_text()) if d]
    pod = next(d for d in docs if d.get("kind") == "Pod")
    ports = [p for c in pod["spec"]["containers"] for p in c.get("ports", []) if "hostPort" in p]
    assert ports == [{"containerPort": 5432, "hostPort": 18855, "hostIP": "127.0.0.1", "protocol": "TCP"}]


# ── alt-ui (operator dashboard) ───────────────────────────────────────────────


def test_alt_ui_is_a_pinned_unit_on_loopback_with_vault_secrets():
    doc = _play("deploy.yml")
    units = {u["name"]: u for u in doc["vars"]["units"]}
    assert units["alt-ui"] == {"name": "alt-ui", "src": "ui.yaml",
                               "configmap": "ui-configmap.yaml", "networks": ["altoguarda-paper"]}
    assert "alt-ui" in doc["vars"]["stack_pods"] and doc["vars"]["ui_image"] == ""
    text = (ROOT / "ansible" / "deploy.yml").read_text()
    assert "ui_image is match(digest_re)" in text
    assert "replace('UI_IMAGE_PLACEHOLDER', ui_image)" in text
    assert "search('alt-ui-alt-ui ' + (ui_image | regex_escape))" in text
    recreate = _task(doc, "Recreate alt-ui")
    assert recreate["when"] == "'alt-ui' in recreate"
    assert "'pod': 'alt-ui'" in recreate["ansible.builtin.command"]["cmd"]
    assert _task(doc, "Wait for alt-ui health")["until"] == "ui_health.rc == 0"
    assert doc["vars"]["verify_ui_provenance"] is True
    checks = {c["image"]: c for c in _task(doc, "Verify image provenance")["vars"]["provenance_checks"]}
    assert checks["{{ ui_image }}"]["signer"] == "{{ ui_provenance_signer }}"
    assert doc["vars"]["ui_provenance_signer"] == "rrbanda/alt-ui/.github/workflows/build.yml"
    pod = yaml.safe_load((ROOT / "kube" / "ui.yaml").read_text())
    c = pod["spec"]["containers"][0]
    assert c["image"].startswith("UI_IMAGE_PLACEHOLDER")
    assert c["ports"] == [{"containerPort": 3000, "hostPort": 3000, "hostIP": "127.0.0.1",
                           "protocol": "TCP"}]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert "env" not in c   # the image binds 0.0.0.0 itself (podman overrides HOSTNAME)
    assert {"configMapRef": {"name": "altoguarda-ui-config"}} in c["envFrom"]
    assert {"secretRef": {"name": "altoguarda-ui-env"}} in c["envFrom"]


def test_alt_ui_secret_and_api_share_the_desk_key_and_scoped_token():
    vault = _vault()
    docs = {d["metadata"]["name"]: d["stringData"] for d in _render(vault) if d.get("kind") == "Secret"}
    ui = docs["altoguarda-ui-env"]
    assert ui == {
        "ALT_UI_AGI_TOKEN": vault["vault_alt_agi_token_alt_ui"],   # scoped read-only token
        "ALT_UI_READER_KEY": vault["vault_agent_api_key"],
        "DESK_ASSERTION_SECRET": vault["vault_desk_assertion_secret"],
    }
    assert docs["altoguarda-api-env"]["DESK_ASSERTION_SECRET"] == ui["DESK_ASSERTION_SECRET"]
    # the api's market endpoints need the paper-account binding (alpaca_paper.configured)
    assert docs["altoguarda-api-env"]["ALPACA_EXPECTED_ACCOUNT_NUMBER"] == vault["vault_alpaca_account_number"]
    # the UI's owner-assertion claims match what the api checks
    ui_cm = yaml.safe_load((ROOT / "kube" / "ui-configmap.yaml").read_text())["data"]
    api_cm = next(d for d in yaml.safe_load_all((ROOT / "kube" / "configmap.yaml").read_text())
                  if d and d.get("kind") == "ConfigMap")["data"]
    for ui_key, api_key in (("DESK_ENVIRONMENT", "ENVIRONMENT"), ("INSTALLATION_ID", "INSTALLATION_ID"),
                            ("OWNER_SUBJECT", "OWNER_SUBJECT"), ("TRADING_MODE", "TRADING_MODE")):
        assert ui_cm[ui_key] == api_cm[api_key]
    # no secret material in the configmap
    assert not any(k.endswith(("TOKEN", "KEY", "SECRET")) for k in ui_cm)
