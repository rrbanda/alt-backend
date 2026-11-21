"""The host wrapper starts only the pinned executor after committed CLI consent."""

import subprocess
import sys
from uuid import uuid4

import pytest

from scripts import local_standing_control as ctl


@pytest.mark.parametrize("accepted", [True, False])
def test_terminal_handoff(monkeypatch, tmp_path, accepted):
    image = "sha256:" + "a" * 64
    (tmp_path / "image").write_text(image)
    monkeypatch.setattr(ctl, "ROOT", tmp_path)
    monkeypatch.setattr(ctl.os, "isatty", lambda fd: True)
    monkeypatch.setattr(ctl, "binding", lambda: ("desk", str(uuid4())))
    monkeypatch.setattr(ctl, "capture", lambda *args: image[7:])
    monkeypatch.setattr(sys, "argv", ["ctl", "enable"])
    commands = []

    def run(argv, *, check):
        assert check
        commands.append(argv)
        if not accepted:
            raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, "run", run)
    if accepted:
        ctl.main()
        assert commands[1] == ["podman", "start", "alpharadar-standing-paper-worker"]
    else:
        with pytest.raises(subprocess.CalledProcessError):
            ctl.main()
        assert len(commands) == 1
    assert commands[0][-2:] == ["owner-enable", "/review/preview.json"]
    worker = " ".join(ctl.args_for("executor", str(uuid4()), image))
    assert all(
        s not in worker
        for s in (
            "alt-paper-control-db",
            "/owner",
            "/readers",
            "DESK_ASSERTION_SECRET",
            "NEXTAUTH_SECRET",
        )
    )
