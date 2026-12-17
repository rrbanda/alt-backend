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
    env.filters["b64encode"] = lambda v: __import__("base64").b64encode(str(v).encode()).decode()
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
        "altoguarda-backup-env", "altoguarda-alerting",       # optional; empty by default
        "ghcr-pull",                                          # k8s image pull secret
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
    assert doc["vars"]["reader_image"] == ""        # reader pinned like the others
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
        "Recreate orb-worker and alt-backend-reader", "Recreate db-maintenance"}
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
    assert set(units) == {"alt-agi", "db", "services", "db-maintenance"}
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
                   "force_recreate"):
        assert needle in decide, needle
    # the secretKeyRef regex finds every pod secret the manifests reference
    manifests = ("agi.yaml", "db.yaml", "services.yaml", "maintenance.yaml")
    text = "".join((ROOT / "kube" / f).read_text() for f in manifests)
    refs = set(re.findall(r"altoguarda-[a-z]+(?:-[a-z]+)*-env", text))
    rendered = {d["metadata"]["name"] for d in _render(_vault())}
    assert refs <= rendered
    # only the Kubernetes-only optional secrets are unreferenced by the podman pods
    assert rendered - refs == {"altoguarda-backup-env", "altoguarda-alerting", "ghcr-pull"}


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
    for f in ("agi.yaml", "db.yaml", "services.yaml", "maintenance.yaml"):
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


def test_down_is_guarded_and_keeps_data():
    down = _play("down.yml")
    assert down["tasks"][0]["name"].startswith("Refuse to stop the stack during market hours")
    assert set(down["vars"]["stack_pods"]) == set(_play("deploy.yml")["vars"]["stack_pods"])
    assert "db-maintenance" in down["vars"]["stack_pods"]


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
