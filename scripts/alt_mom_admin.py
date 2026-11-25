"""Explicit local administrator operations for the existing Podman Paper installation."""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from uuid import UUID

from scripts.local_standing_control import ROOT, args_for, binding, capture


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
            "review-auto-paper",
            "review-validation-once",
            "approve-validation-once",
            "pause-auto-paper",
            "stop-auto-paper",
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
    parser.add_argument("--review-ref")
    parser.add_argument("--floor")
    parser.add_argument("--ceiling")
    parsed = parser.parse_args()
    action = parsed.action
    if parsed.floor is not None and (
        action != "review-auto-paper"
        or not re.fullmatch(r"[1-9][0-9]{0,6}(?:\.[0-9]{1,2})?", parsed.floor)
    ):
        parser.error("A positive dollar floor in cents is for the exceptional review only.")
    if (action == "activate-paper") != bool(parsed.scope):
        parser.error("Select --scope mechanical or --scope swing for activation only.")
    if parsed.entry_time and action != "activate-paper":
        parser.error("entry time is for activation only")
    private(ROOT, True)
    if action.endswith("-auto-paper") or action.endswith("-validation-once"):
        from scripts.pilot_supervisor import pinned_worker

        if not os.getuid() or os.stat("/dev/console").st_uid != os.getuid():
            raise ValueError("MAC_CONSOLE_OWNER_REQUIRED")
        path = ROOT / "ranked-pilot-binding.json"
        private(path)
        cfg = json.loads(path.read_bytes())
        desk, native = binding()
        image = cfg["image"]
        if action.endswith("-validation-once"):
            pinned_worker(cfg, (desk, native), capture)
            if action == "review-validation-once":
                if not re.fullmatch(r"[1-9][0-9]{0,2}(?:\.[0-9]{1,2})?", parsed.ceiling or ""):
                    raise ValueError("EXPLICIT_PRICE_CEILING_REQUIRED")
                subprocess.run(
                    [
                        "podman",
                        "run",
                        "--rm",
                        *args_for("control", native, image, admin=True),
                        image,
                        "python",
                        "-Bm",
                        "scripts.validation_once_control",
                        "review",
                        "--desk",
                        desk,
                        "--ceiling",
                        parsed.ceiling,
                    ],
                    check=True,
                )
            else:
                if not re.fullmatch("[0-9a-f]{64}", parsed.review_ref or ""):
                    raise ValueError("EXACT_VALIDATION_RECEIPT_REQUIRED")
                packet = sys.stdin.buffer.read(65537)
                if not 0 < len(packet) <= 65536:
                    raise ValueError("EXACT_VALIDATION_RECEIPT_REQUIRED")
                subprocess.run(
                    [
                        "podman",
                        "run",
                        "--rm",
                        "-i",
                        *args_for("control", native, image, admin=True, stop=True),
                        image,
                        "python",
                        "-Bm",
                        "scripts.validation_once_control",
                        "accept",
                        "--desk",
                        desk,
                        "--uid",
                        str(os.getuid()),
                        "--ref",
                        parsed.review_ref,
                    ],
                    input=packet,
                    check=True,
                )
            return
        if action in ("review-auto-paper", "enable-auto-paper"):
            pinned_worker(cfg, (desk, native), capture)
        elif (desk, native) != (cfg["desk"], cfg["native"]) or not native.endswith("7e7f"):
            raise ValueError("AUTO_PAPER_INSTALLATION_CHANGED")
        base = ["podman", "run", "--rm", *args_for("control", native, image, admin=True, stop=True)]
        if action == "review-auto-paper":
            subprocess.run(
                [
                    *base,
                    image,
                    "python",
                    "-Bm",
                    "scripts.pilot_eligibility",
                    "local-review",
                    *(["--floor", parsed.floor] if parsed.floor is not None else []),
                    "--desk",
                    desk,
                ],
                check=True,
            )
            return
        cmd = {
            "enable-auto-paper": "accept-local-review",
            "pause-auto-paper": "pause-entries",
            "stop-auto-paper": "stop-paper",
        }[action]
        packet = None
        opts = []
        if cmd == "accept-local-review":
            if not re.fullmatch("[a-f0-9]{64}", parsed.review_ref or ""):
                raise ValueError("EXACT_LOCAL_REVIEW_REQUIRED")
            packet = sys.stdin.buffer.read(65537)
            if not packet or len(packet) > 65536:
                raise ValueError("EXACT_LOCAL_REVIEW_REQUIRED")
            base.append("-i")
            opts = ["--review-ref", parsed.review_ref]
        subprocess.run(
            [
                *base,
                image,
                "python",
                "-Bm",
                "scripts.paper_admin",
                cmd,
                "--desk",
                desk,
                "--uid",
                str(os.getuid()),
                "--json",
                *opts,
            ],
            input=packet,
            check=True,
        )
        return
    file = ROOT / "admin-binding.json"
    private(file)
    b = json.loads(file.read_text())
    image = b["image"]
    native = str(UUID(b["native"]))
    worker = "alpharadar-standing-paper-worker"
    if action in ("pause-entries", "stop-paper") and b.get("successorImage"):
        image = b["successorImage"]
    if (
        action in ("activate-paper", "approve-nov24-mechanical")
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
