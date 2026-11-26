import json

import pytest

from ops.portable import handoffctl as guard


@pytest.mark.parametrize(
    "fault", ["none", "wrong-manifest", "wrong-architecture", "source-attached"]
)
def test_cannot_adopt_unverified_platform_or_busy_ledger(monkeypatch, fault):
    arch = "arm64"
    pin = guard.PLATFORMS[arch]
    services = {
        n: dict(image=pin, pull_policy="never")
        for n in ("executor", "supervisor", "observer", "scanner", "api", "capture")
    }
    services["executor"]["environment"] = {"PAPER_EXECUTOR_IMAGE": pin}
    services["db"] = dict(image="sha256:" + "0" * 64, container_name="fixture-ledger")
    manifest = guard.MANIFESTS["amd64" if fault == "wrong-manifest" else arch]

    def call(*args):
        if "config" in args:
            return json.dumps(
                dict(services=services, volumes={"data": {"name": "fixture", "external": True}})
            )
        if "info" in args:
            return arch
        if "image" in args:
            return (
                f"linux {'amd64' if fault == 'wrong-architecture' else arch} {manifest} {pin[7:]}"
            )
        if "volume" in args:
            return "fixture"
        if "ps" in args:
            return "parked" if fault == "source-attached" else ""
        if "inspect" in args:
            return "{}"
        pytest.fail("unexpected operation")

    monkeypatch.setattr(guard, "call", call)
    if fault == "none":
        guard.check(("podman", "compose"))
    else:
        with pytest.raises(SystemExit, match="MISMATCH|OLD_LEDGER_ATTACHMENT_PRESENT"):
            guard.check(("podman", "compose"))
