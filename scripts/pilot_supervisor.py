"""Single launchd tick as the local Podman owner. Installation does not authorize entry."""

import json
import re

from scripts.alt_mom_admin import private
from scripts.local_standing_control import ROOT, args_for, binding, capture

WORKER = "alpharadar-ranked-paper-worker"
WORKER_CMD = ["python", "-B", "-m", "scripts.ranked_pilot_worker"]


def handover_monitor(cfg, podman):
    """Only after a committed exceptional review, before the one-time PATCH."""
    cmd = ["python", "-B", "-u", "-m", "scripts.spy_protection_monitor"]
    pins = cfg.get("repriceMonitors") or {}
    ids = []
    for name, key in (
        ("alpharadar-spy-protection-monitor", "original"),
        ("alpharadar-spy-reprice-monitor", "replacement"),
    ):
        ident = podman("inspect", name, "--format", "{{.Id}}")
        if (
            not re.fullmatch("[0-9a-f]{64}", ident)
            or ident != pins.get(key)
            or json.loads(podman("inspect", ident, "--format", "{{json .Config.Cmd}}")) != cmd
            or "sha256:" + podman("inspect", ident, "--format", "{{.Image}}")
            != (cfg["image"] if key == "replacement" else pins.get("originalImage"))
        ):
            raise ValueError("MONITOR_HANDOVER_PIN_CHANGED")
        ids.append(ident)
    if podman("inspect", ids[0], "--format", "{{.State.Running}}") == "true":
        podman("stop", ids[0])
    if podman("inspect", ids[1], "--format", "{{.State.Running}}") == "false":
        podman("start", ids[1])
    if podman("inspect", ids[1], "--format", "{{.State.Running}}") != "true":
        raise ValueError("MONITOR_HANDOVER_UNCONFIRMED")


def pinned_worker(cfg, bound, podman):
    desk, native = bound
    image = cfg["image"]
    if (
        native != cfg["native"]
        or desk != cfg["desk"]
        or not native.endswith("7e7f")
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
    ):
        raise ValueError("AUTO_PAPER_INSTALLATION_CHANGED")
    # Use the inspected container ID, not a re-resolvable name, for the start.
    ident = podman("inspect", WORKER, "--format", "{{.Id}}")
    if not re.fullmatch(r"[0-9a-f]{64}", ident):
        raise ValueError("AUTO_PAPER_CONTAINER_UNKNOWN")
    if (
        "sha256:" + podman("inspect", ident, "--format", "{{.Image}}") != image
        or json.loads(podman("inspect", ident, "--format", "{{json .Config.Cmd}}")) != WORKER_CMD
    ):
        raise ValueError("AUTO_PAPER_RELEASE_CHANGED")
    return ident


def supervise(cfg, bound, podman):
    ident = pinned_worker(cfg, bound, podman)
    desk, native = bound
    image = cfg["image"]
    result = json.loads(
        podman(
            "run",
            "--rm",
            *args_for("control", native, image, admin=True),
            image,
            "python",
            "-B",
            "-m",
            "scripts.pilot_eligibility",
            "tick",
            "--desk",
            desk,
        )
    )
    recovery = result.get("state") in {"PAUSED", "DISABLED"} and "recoveryRef" in result
    if result.get("state") == "WAITING_FOR_SPY_EXIT" and "repriceRef" in result:
        ref = result["repriceRef"]
        if not re.fullmatch(r"[0-9a-f]{64}", ref):
            raise ValueError("EXACT_REPRICE_CONSENT_REQUIRED")
        handover_monitor(cfg, podman)
        return podman(
            "run",
            "--rm",
            *args_for("executor", native, image),
            image,
            "python",
            "-B",
            "-m",
            "scripts.spy_reprice_tick",
            "--ref",
            ref,
        )
    if not recovery and result.get("state") not in {"ACTIVATED", "ALREADY_CONSUMED"}:
        if result.get("state") == "INCIDENT":
            raise ValueError(result.get("reason") or "QUALIFICATION_FAILED")
        return result["state"]
    if not re.fullmatch(r"[0-9a-f]{64}", result.get("recoveryRef" if recovery else "ref", "")):
        raise ValueError("COMMITTED_RECEIPT_REQUIRED")
    if podman("inspect", ident, "--format", "{{.State.Running}}") == "false":
        podman("start", ident)
    if podman("inspect", ident, "--format", "{{.State.Running}}") != "true":
        raise ValueError("WORKER_START_UNCONFIRMED")
    return result["state"] + "_RECONCILING" if recovery else "RUNNING"


def main():
    private(ROOT, True)
    path = ROOT / "ranked-pilot-binding.json"
    private(path)
    print(supervise(json.loads(path.read_bytes()), binding(), capture))


if __name__ == "__main__":
    main()
