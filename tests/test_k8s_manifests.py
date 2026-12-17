"""Kubernetes manifests (kube/k8s/) and ansible/deploy-k8s.yml.

generated.yaml is produced from the podman pod specs (single source of truth); these
tests fail if it is stale or if a Kubernetes-only safety property regresses.
"""
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
K8S = ROOT / "kube" / "k8s"
pytestmark = pytest.mark.skipif(not K8S.is_dir(), reason="kube/ not in the runtime image")


def _gen():
    spec = importlib.util.spec_from_file_location("gen_k8s", ROOT / "scripts" / "gen_k8s.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def _base() -> list[dict]:
    out: list[dict] = []
    for f in ("generated.yaml", "namespace.yaml", "backups-pvc.yaml", "cronjobs.yaml",
              "pdb.yaml", "networkpolicies.yaml"):
        out += _docs(K8S / "base" / f)
    return out


def test_generated_manifests_are_up_to_date():
    assert (K8S / "base" / "generated.yaml").read_text() == _gen().generate(), (
        "kube/k8s/base/generated.yaml is stale — run: python scripts/gen_k8s.py")


def test_deployments_are_single_instance_recreate():
    deps = [d for d in _base() if d["kind"] == "Deployment"]
    assert {d["metadata"]["name"] for d in deps} == {
        "db", "alt-agi", "api", "orb-worker", "alt-backend-reader", "hermes"}
    for d in deps:
        spec = d["spec"]
        assert spec["replicas"] == 1, d["metadata"]["name"]
        assert spec["strategy"] == {"type": "Recreate"}, d["metadata"]["name"]   # never overlap
        pod = spec["template"]["spec"]
        assert pod["enableServiceLinks"] is False                               # no DB_PORT=tcp://…
        assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        for c in pod["containers"] + pod.get("initContainers", []):
            for p in c.get("ports", []) or []:
                assert "hostPort" not in p and "hostIP" not in p
        assert spec["selector"]["matchLabels"] == {"app.kubernetes.io/name": d["metadata"]["name"]}
    worker = next(d for d in deps if d["metadata"]["name"] == "orb-worker")
    assert worker["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] >= 60


def test_services_cover_every_hostname_the_config_uses():
    services = {d["metadata"]["name"] for d in _base() if d["kind"] == "Service"}
    cfg = "".join((ROOT / "kube" / f).read_text() for f in ("configmap.yaml", "agi-configmap.yaml"))
    hosts = set(re.findall(r"http://([a-z0-9-]+):\d+", cfg))
    hosts.add(re.search(r'POSTGRES_HOST: "([a-z0-9-]+)"', cfg).group(1))
    hosts -= {"localhost", "127"}
    assert hosts <= services, hosts - services
    assert "orb-worker" in services                                             # metrics scrape


def test_every_referenced_secret_comes_from_the_vault_template():
    text = "".join(yaml.safe_dump(d) for d in _base())
    refs = set(re.findall(r"name: (altoguarda-[a-z-]+)\n", text))
    tpl = (ROOT / "ansible" / "templates" / "kube-secrets.yml.j2").read_text()
    rendered = set(re.findall(r"^  name: (altoguarda-[a-z-]+)$", tpl, flags=re.M))
    secret_refs = {r for r in refs if r.endswith("-env")} | {"altoguarda-alerting"} & refs
    assert secret_refs <= rendered, secret_refs - rendered


def test_network_policies_default_deny_and_db_is_restricted():
    pols = {d["metadata"]["name"]: d for d in _base() if d["kind"] == "NetworkPolicy"}
    assert pols["default-deny"]["spec"] == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}
    db = pols["db"]["spec"]
    assert db["podSelector"] == {"matchLabels": {"app.kubernetes.io/name": "db"}}
    allowed = db["ingress"][0]["from"][0]["podSelector"]["matchExpressions"][0]["values"]
    assert set(allowed) == {"api", "orb-worker", "alt-backend-reader"}
    egress = pols["broker-egress"]["spec"]["podSelector"]["matchExpressions"][0]["values"]
    assert "orb-worker" in egress
    assert "alt-backend-reader" not in egress                  # reader never reaches the internet


def test_backup_and_retention_cronjobs():
    jobs = {d["metadata"]["name"]: d for d in _base() if d["kind"] == "CronJob"}
    b, r = jobs["orb-db-backup"]["spec"], jobs["orb-db-retention"]["spec"]
    assert b["schedule"] == "30 22 * * *" and r["schedule"] == "45 22 * * 0"
    for spec in (b, r):
        assert spec["timeZone"] == "Etc/UTC" and spec["concurrencyPolicy"] == "Forbid"
    dump = b["jobTemplate"]["spec"]["template"]["spec"]["initContainers"][0]["command"][-1]
    assert "pg_dump -Fc" in dump and "pg_restore --list" in dump
    retention = r["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["command"][-1]
    assert "orb_archive_old_sessions(90)" in retention
    pdb = next(d for d in _base() if d["kind"] == "PodDisruptionBudget")
    assert pdb["spec"]["selector"]["matchLabels"] == {"app.kubernetes.io/name": "orb-worker"}


def test_deploy_k8s_playbook_guarantees():
    doc = yaml.safe_load((ROOT / "ansible" / "deploy-k8s.yml").read_text())[0]
    pre = [t["name"] for t in doc["pre_tasks"]]
    assert pre[0].startswith("Refuse to deploy during market hours")
    for n in ("Require images pinned by digest (Kubernetes cannot use local images)",
              "Verify image provenance", "Assert scoped alt-agi tokens are defined in the vault",
              "Cluster reachable and permitted"):
        assert n in pre, n
    tasks = doc["tasks"]
    names = [t["name"] for t in tasks]
    apply = tasks[names.index("Apply")]
    assert apply["when"] == "plan.rc == 1"                                       # idempotent
    assert names.index("Pre-deploy backup job") < names.index("Apply")
    assert "Deployment/(db|api)" in tasks[names.index("Pre-deploy backup job")]["when"]
    for t in tasks:
        if "secret" in t["name"].lower() and "ansible.builtin.command" in t:
            assert t.get("no_log") is True, t["name"]
    assert doc["vars"]["deployments"] == [
        "alt-agi", "db", "api", "orb-worker", "alt-backend-reader", "hermes"]


@pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl not installed")
def test_kustomize_renders_base_and_monitoring_component(tmp_path):
    out = subprocess.run(["kubectl", "kustomize", str(K8S / "base")],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    kinds = {d["kind"] for d in yaml.safe_load_all(out.stdout) if d}
    assert {"Deployment", "Service", "CronJob", "NetworkPolicy", "PodDisruptionBudget"} <= kinds
    # Like deploy-k8s.yml's overlay: relative paths (kustomize rejects absolute ones).
    import os

    base = os.path.relpath(K8S / "base", tmp_path)
    mon = os.path.relpath(K8S / "components" / "monitoring", tmp_path)
    (tmp_path / "kustomization.yaml").write_text(f"resources: [{base}]\ncomponents: [{mon}]\n")
    out = subprocess.run(["kubectl", "kustomize", str(tmp_path)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "PrometheusRule" in out.stdout and "ServiceMonitor" in out.stdout


def test_playbook_vars_do_not_shadow_jinja_globals():
    """A play var named `namespace` shadowed Jinja's namespace() and broke the secrets
    template at runtime ("cannot assign attribute on non-namespace")."""
    reserved = {"namespace", "range", "dict", "lipsum", "cycler", "joiner"}
    for play in ("deploy.yml", "deploy-k8s.yml", "down.yml"):
        doc = yaml.safe_load((ROOT / "ansible" / play).read_text())[0]
        assert not reserved & set(doc.get("vars", {})), (play, reserved & set(doc["vars"]))


# ── Hermes (agent tier) runs in its own container, podman and Kubernetes ─────


def _all_pod_specs(path: Path) -> list[tuple[str, str, dict]]:
    out = []
    for d in _docs(path):
        if d["kind"] == "Pod":
            out.append((d["kind"], d["metadata"]["name"], d["spec"]))
        elif d["kind"] == "Deployment":
            out.append((d["kind"], d["metadata"]["name"], d["spec"]["template"]["spec"]))
    return out


def test_hermes_is_its_own_single_container_pod_on_podman():
    pods = {name: spec for _, name, spec in _all_pod_specs(ROOT / "kube" / "hermes.yaml")}
    assert set(pods) == {"hermes"}
    spec = pods["hermes"]
    assert [c["name"] for c in spec["containers"]] == ["hermes"]           # nothing co-located
    assert spec["containers"][0]["image"] == "HERMES_IMAGE_PLACEHOLDER"
    claims = [v["persistentVolumeClaim"]["claimName"] for v in spec["volumes"]
              if "persistentVolumeClaim" in v]
    assert claims == ["hermes-data"]                                        # own data volume
    # no other podman pod carries the Hermes image or a hermes container
    for f in ("agi.yaml", "db.yaml", "services.yaml", "maintenance.yaml"):
        for _, name, other in _all_pod_specs(ROOT / "kube" / f):
            for c in other["containers"] + other.get("initContainers", []):
                assert c["name"] != "hermes" and "HERMES_IMAGE" not in c["image"], (f, name)


def test_hermes_is_its_own_deployment_on_kubernetes():
    specs = {name: spec for kind, name, spec in _all_pod_specs(K8S / "base" / "generated.yaml")}
    hermes = specs["hermes"]
    assert [c["name"] for c in hermes["containers"]] == ["hermes"]
    for name, spec in specs.items():
        if name != "hermes":
            assert all(c["name"] != "hermes" and "HERMES_IMAGE" not in c["image"]
                       for c in spec["containers"] + spec.get("initContainers", [])), name
    base = _base()
    assert any(d["kind"] == "Service" and d["metadata"]["name"] == "hermes" for d in base)
    assert any(d["kind"] == "PersistentVolumeClaim" and d["metadata"]["name"] == "hermes-data"
               for d in base)
    pols = {d["metadata"]["name"]: d for d in base if d["kind"] == "NetworkPolicy"}
    pol = pols["hermes"]
    assert pol["spec"]["ingress"][0]["from"] == [
        {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "alt-agi"}}}]   # only alt-agi


def test_both_deploy_paths_run_hermes_as_a_separate_unit():
    podman = yaml.safe_load((ROOT / "ansible" / "deploy.yml").read_text())[0]
    units = {u["name"]: u for u in podman["vars"]["units"]}
    assert units["hermes"]["src"] == "hermes.yaml" and "hermes" in podman["vars"]["stack_pods"]
    k8s = yaml.safe_load((ROOT / "ansible" / "deploy-k8s.yml").read_text())[0]
    assert "hermes" in k8s["vars"]["deployments"]


def test_hermes_runs_with_minimal_capabilities():
    """Third-party agent with an LLM key and a write-scoped token: drop everything except
    what its s6 init needs to drop privileges."""
    spec = next(s for _, n, s in _all_pod_specs(ROOT / "kube" / "hermes.yaml") if n == "hermes")
    sc = spec["containers"][0]["securityContext"]
    assert sc["allowPrivilegeEscalation"] is False
    assert sc["capabilities"]["drop"] == ["ALL"]
    assert set(sc["capabilities"]["add"]) <= {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID",
                                               "SETGID", "KILL"}
    gen = {n: s for _, n, s in _all_pod_specs(K8S / "base" / "generated.yaml")}
    assert all(s["automountServiceAccountToken"] is False for s in gen.values())
