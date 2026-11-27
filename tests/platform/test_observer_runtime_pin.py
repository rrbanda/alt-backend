import pytest

from ops.portable.handoffctl import MANIFESTS, PLATFORMS, verify_running


def test_recreated_observer_cannot_pass_on_local_image_pin_alone():
    pin = PLATFORMS["arm64"][7:]
    manifest = MANIFESTS["arm64"]
    verify_running(
        [("boundary", pin, manifest, "running"), ("observer", pin, manifest, "running")], "arm64"
    )
    for image, ref, state in [
        ("b" * 64, manifest, "running"),
        (pin, "sha256:" + "c" * 64, "running"),
        (pin, manifest, "created"),
    ]:
        with pytest.raises(SystemExit, match="RUNNING_IMAGE_OR_STATE_CHANGED: observer"):
            verify_running(
                [("boundary", pin, manifest, "running"), ("observer", image, ref, state)], "arm64"
            )
