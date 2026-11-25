"""Compile and launch the native panel with an isolated bundle-local control recorder."""

import plistlib
import subprocess
import sys
import time
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "darwin", reason="requires AppKit and a Mac login")
def test_launch_only_reviews_policy(tmp_path: Path) -> None:
    contents = tmp_path / "Panel.app/Contents"
    scripts = contents / "Resources/scripts"
    scripts.mkdir(parents=True)
    executable = contents / "MacOS/Panel"
    executable.parent.mkdir()
    (contents / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "Panel",
                "CFBundlePackageType": "APPL",
                "CFBundleIdentifier": "local.altoguarda.fixture.panel",
            }
        )
    )
    log = tmp_path / "calls"
    (scripts / "alt_mom_admin.py").write_text(
        f"from pathlib import Path\nimport sys\nwith Path({str(log)!r}).open('a') as out:\n"
        "    print(sys.argv[1:],file=out)\n"
        'print(\'{"policy":{"mode":"PAPER"},"ref":"fixture"}\')\n'
    )
    subprocess.run(["swiftc", "scripts/RankedPaperPanel.swift", "-o", executable], check=True)
    with subprocess.Popen([executable]) as panel:
        try:
            deadline = time.monotonic() + 15
            while not log.exists() and time.monotonic() < deadline and panel.poll() is None:
                time.sleep(0.05)
            assert log.read_text().splitlines() == ["['review-auto-paper']"]
            assert panel.poll() is None
        finally:
            panel.terminate()
            panel.wait(timeout=5)
