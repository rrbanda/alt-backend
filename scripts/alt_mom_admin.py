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
            "approve-successor",
            "pause-entries",
            "stop-paper",
        ),
    )
    parser.add_argument("--original")
    parser.add_argument("--review-ref")
    parser.add_argument("--accept-original-unknown", action="store_true")
    parser.add_argument("--scope", choices=("mechanical", "swing"))
    parser.add_argument(
        "--entry-time",
        choices=("09:30", "09:45"),
        help="Paper entry minute in New York time (legacy default 09:45)",
    )
    parsed = parser.parse_args()
    action = parsed.action
    successor = action == "approve-successor"
    if successor != all((parsed.original, parsed.review_ref, parsed.accept_original_unknown)) or (
        not successor and any((parsed.original, parsed.review_ref, parsed.accept_original_unknown))
    ):
        parser.error(
            "Successor approval requires its exact original, review digest and uncertainty acceptance."
        )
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
    legacy_worker = worker
    if successor or action in ("pause-entries", "stop-paper") and b.get("successorImage"):
        image = b["successorImage"]
    if successor:
        if "sha256:" + capture("inspect", legacy_worker, "--format", "{{.Image}}") != b["image"]:
            raise ValueError("LEGACY_RELEASE_CHANGED")
        worker = "alpharadar-successor-paper-worker"
        collector = "alpharadar-successor-preflight"
        if (
            "sha256:" + capture("inspect", collector, "--format", "{{.Image}}") != image
            or json.loads(capture("inspect", collector, "--format", "{{json .Config.Cmd}}"))
            != [
                "python",
                "-B",
                "-m",
                "scripts.mechanical_close_receipt",
                parsed.original,
                "--wait-for-preflight",
            ]
            or capture("inspect", collector, "--format", "{{.State.Status}}") != "created"
            or capture("inspect", worker, "--format", "{{.State.Status}}") != "created"
        ):
            raise ValueError("QUALIFIED_SUCCESSOR_INSTALLATION_REQUIRED")
    if (
        action
        in ("activate-paper", "approve-nov24-mechanical", "approve-successor", "enable-auto-paper")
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
            *(
                [
                    "--original",
                    parsed.original,
                    "--review-ref",
                    parsed.review_ref,
                    "--accept-original-unknown",
                ]
                if successor
                else []
            ),
        ],
        check=True,
    )
    if action in (
        "activate-paper",
        "approve-nov24-mechanical",
        "approve-successor",
        "enable-auto-paper",
    ):
        try:
            if successor:
                # The account's existing recovery worker is kept until consent
                # commits. The local Run action transfers execution; no morning
                # command and no second stream consumer. Never rearm its ticket.
                subprocess.run(["podman", "stop", legacy_worker], check=True)
                if capture("inspect", legacy_worker, "--format", "{{.State.Running}}") != "false":
                    raise ValueError("LEGACY_WRITER_STILL_RUNNING")
            subprocess.run(["podman", "start", worker], check=True)
            if successor:
                subprocess.run(["podman", "start", collector], check=True)
        except subprocess.CalledProcessError:
            parser.exit(
                1, "Authority committed; worker start unconfirmed. Inspect before retrying.\n"
            )


if __name__ == "__main__":
    main()
