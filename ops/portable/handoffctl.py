"""AR-004: one-time operator CLI for production Compose; no grant or retirement operations."""

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[2] / "compose.paper.handoff.yaml"
PROJECT = "altoguarda-paper-production"
PLATFORMS = {
    "arm64": "sha256:7e20eda6eb959f77db472b6039d9c1c89db9726b084b4c71f5406a754d37c6d5",
    "amd64": "sha256:4d70be431408ad1f0c778e92a91b012f367668d3379d7fb8edc95138cdae3709",
}
MANIFESTS = {
    "arm64": "sha256:3ad03fd902cc7cd0106a6a15203f0c9af4b7e72708b67ede36945b1751fd867e",
    "amd64": "sha256:73f7026ed67333e752677b825c88d6f8f56652b6652fab60c4887dd2858d6644",
}


def call(*argv):
    p = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    if p.returncode:
        raise SystemExit(f"{argv[0]} {argv[1]} failed ({p.returncode})")
    return p.stdout.strip()


def verify_running(rows, arch):
    """Engine inspection of actual container IDs, not tags or Compose intent."""
    if not rows:
        raise SystemExit("NO_RUNNING_CONTAINER")
    for name, image, manifest, state in rows:
        if (
            "sha256:" + image.removeprefix("sha256:") != PLATFORMS[arch]
            or manifest != MANIFESTS[arch]
            or state != "running"
        ):
            raise SystemExit("RUNNING_IMAGE_OR_STATE_CHANGED: " + name)


def verify_services(c):
    arch = call("podman", "info", "--format", "{{.Host.Arch}}")
    rows = []
    for name in ("api", "capture", "scanner", "observer", "supervisor", "executor"):
        ids = call(*c, "ps", "-q", name).split()
        if len(ids) != 1:
            raise SystemExit("EXACTLY_ONE_CONTAINER_REQUIRED: " + name)
        info = call(
            "podman", "inspect", ids[0], "--format", "{{.Image}} {{.ImageDigest}} {{.State.Status}}"
        ).split()
        rows.append((name, *info))
    verify_running(rows, arch)


def check(c):
    cfg = json.loads(call(*c, "config", "--format", "json"))
    services = cfg["services"]
    db = services["db"]
    ex = services["executor"]
    plat = call("podman", "info", "--format", "{{.Host.Arch}}")
    pin = PLATFORMS[plat]
    for service in ("executor", "supervisor", "observer", "scanner", "api", "capture"):
        item = services[service]
        if item["image"] != pin or item["pull_policy"] != "never":
            raise SystemExit("IMMUTABLE_IMAGE_REQUIRED: " + service)
    if ex["environment"]["PAPER_EXECUTOR_IMAGE"] != pin:
        raise SystemExit("RELEASE_BINDING_MISMATCH")
    actual = call(
        "podman",
        "image",
        "inspect",
        pin,
        "--format",
        "{{.Os}} {{.Architecture}} {{.Digest}} {{.Id}}",
    ).split()
    if (
        len(actual) != 4
        or actual[:3] != ["linux", plat, MANIFESTS[plat]]
        or ("sha256:" + actual[3].removeprefix("sha256:") != pin)
    ):
        raise SystemExit("LOCAL_PLATFORM_MANIFEST_OR_CONFIG_MISMATCH")
    for volume in cfg["volumes"].values():
        if volume.get("external"):
            call("podman", "volume", "inspect", volume["name"], "--format", "{{.Name}}")
    ledger = cfg["volumes"]["data"]["name"]
    # Include STOPPED containers: they can be restarted later. Name alone
    # is insufficient; require the project/service labels of the managed DB.
    users = call("podman", "ps", "-aq", "--filter", "volume=" + ledger).split()
    if len(users) > 1:
        raise SystemExit("MULTIPLE_LEDGER_ATTACHMENTS")
    for cid in users:
        labels = (
            json.loads(call("podman", "inspect", cid, "--format", "{{json .Config.Labels}}")) or {}
        )
        if (labels.get("com.docker.compose.project"), labels.get("com.docker.compose.service")) != (
            PROJECT,
            "db",
        ):
            raise SystemExit("OLD_LEDGER_ATTACHMENT_PRESENT")
        if (
            call("podman", "inspect", cid, "--format", "{{.Name}}").lstrip("/")
            != db["container_name"]
        ):
            raise SystemExit("LEDGER_CONTAINER_NAME_CHANGED")
    if not re.fullmatch("sha256:[0-9a-f]{64}", db["image"]):
        raise SystemExit("PG_IMAGE_ID_REQUIRED")
    print(f"config verified: linux/{plat}, {pin}. Not a grant or broker receipt.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("check", "up", "status", "verify-observer"))
    p.add_argument("--env-file", type=Path)
    p.add_argument("--imagestore", type=Path, help="Qualification observer inspection only")
    a = p.parse_args()
    if a.action == "verify-observer":
        engine = ["podman"] + (["--imagestore", str(a.imagestore)] if a.imagestore else [])
        arch = call(*engine, "info", "--format", "{{.Host.Arch}}")
        rows = []
        for name in ("alt-qual-exact-observer", "alt-qual-exact-boundary"):
            values = call(
                *engine,
                "inspect",
                name,
                "--format",
                "{{.Image}} {{.ImageDigest}} {{.State.Status}}",
            ).split()
            rows.append((name, *values))
        verify_running(rows, arch)
        print(json.dumps(rows))
        return
    if not a.env_file or a.imagestore:
        p.error("Production commands require --env-file and the configured engine")
    if a.env_file.stat().st_mode & 0o077:
        raise SystemExit("PRIVATE_ENV_FILE_REQUIRED")
    c = (
        "podman",
        "compose",
        "--env-file",
        os.fspath(a.env_file.resolve()),
        "-p",
        PROJECT,
        "-f",
        os.fspath(CONFIG),
    )
    if a.action == "status":
        print(call(*c, "ps", "-a"))
        verify_services(c)
        return
    check(c)
    if a.action == "up":
        print(
            call(*c, "up", "--pull", "never", "--no-build", "-d", "--wait", "--wait-timeout", "90")
        )
        verify_services(c)


if __name__ == "__main__":
    main()
