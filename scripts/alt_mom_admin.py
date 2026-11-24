"""Explicit local administrator operations for the existing Podman Paper installation."""

import argparse
import json
import os
import stat
import subprocess
from uuid import UUID

from scripts.local_standing_control import ROOT, args_for, capture


def private(path, directory=False):
    s = path.lstat()
    if (
        s.st_uid != os.geteuid()
        or s.st_mode & 0o077
        or not (stat.S_ISDIR if directory else stat.S_ISREG)(s.st_mode)
    ):
        raise ValueError("PRIVATE_OWNER_PROFILE_REQUIRED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "activate-paper",
            "enable-auto-paper",
            "approve-nov24-mechanical",
            "pause-entries",
            "stop-paper",
        ),
    )
    parser.add_argument("--scope", choices=("mechanical", "swing"))
    parser.add_argument(
        "--entry-time",
        choices=("09:30", "09:45"),
        help="Paper entry minute in New York time (legacy default 09:45)",
    )
    parsed = parser.parse_args()
    action = parsed.action
    if (action == "activate-paper") != bool(parsed.scope):
        parser.error("Select --scope mechanical or --scope swing for activation only.")
    if parsed.entry_time and action != "activate-paper":
        parser.error("entry time is for activation only")
    private(ROOT, True)
    file = ROOT / "admin-binding.json"
    private(file)
    b = json.loads(file.read_text())
    image = b["image"]
    native = str(UUID(b["native"]))
    worker = "alpharadar-standing-paper-worker"
    if action in ("pause-entries", "stop-paper") and b.get("successorImage"):
        image = b["successorImage"]
    if (
        action in ("activate-paper", "approve-nov24-mechanical", "enable-auto-paper")
        and "sha256:" + capture("inspect", worker, "--format", "{{.Image}}") != image
    ):
        raise ValueError("EXECUTOR_RELEASE_CHANGED")
    # The protected host profile and existing Podman control secret are the
    # administrative boundary. The UID is audit metadata, not a credential.
    args = args_for(
        "control",
        native,
        image,
        admin=True,
        stop=action not in ("activate-paper", "approve-nov24-mechanical", "enable-auto-paper"),
    )
    if action == "enable-auto-paper":
        packet = ROOT / "auto-paper-signed.json"
        private(packet)
        args += ["-v", f"{packet}:/pilot-signed-policy:ro"]
    subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            *args,
            image,
            "python",
            "-m",
            "scripts.paper_admin",
            action,
            "--desk",
            b["desk"],
            "--uid",
            str(os.geteuid()),
            *(["--entry-time", parsed.entry_time] if parsed.entry_time else []),
            *(["--scope", parsed.scope] if parsed.scope else []),
        ],
        check=True,
    )
    if action in ("activate-paper", "approve-nov24-mechanical"):
        try:
            subprocess.run(["podman", "start", worker], check=True)
        except subprocess.CalledProcessError:
            parser.exit(
                1, "Authority committed; worker start unconfirmed. Inspect before retrying.\n"
            )


if __name__ == "__main__":
    main()
