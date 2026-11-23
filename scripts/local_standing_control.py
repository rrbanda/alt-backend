"""Local Podman operator entry point. Installation and enrollment confer no grant."""

import argparse
import json
import os
import subprocess
from pathlib import Path
from uuid import UUID

ROOT = Path.home() / ".local/share/alpharadar/paper-momentum/headless"
DB = "alpharadar-basic-observe-db"
NETWORK = "alpharadar-basic-observe"
PROFILE = "paper:local-strategy-shadow"


def capture(*args):
    return subprocess.check_output(["podman", *args], text=True).strip()


def binding():
    row = capture(
        "exec",
        DB,
        "psql",
        "-XAt",
        "-U",
        "observer",
        "-d",
        "observer",
        "-c",
        "select id,broker_account_ref from accounts "
        "where scope='paper:local-strategy-shadow' and disconnected_at is null "
        "and provider='ALPACA' and method='BROKER_READ'",
    )
    desk, native = row.split("|")
    UUID(native)
    return desk, native


def args_for(role, native, image, *, admin=False, stop=False):
    if (
        role not in {"control", "reader", "executor"}
        or not image.startswith("sha256:")
        or len(image) != 71
    ):
        raise ValueError("PINNED_LOCAL_RELEASE_REQUIRED")
    args = [
        "--cap-drop=all",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--tmpfs",
        "/tmp",
        "--network",
        NETWORK,
        "--network",
        "podman",
    ]
    # Prefer the verified lower-metric outbound route while retaining private
    # DB DNS/connectivity. Never grant a container NET_ADMIN to change routes.
    if (ROOT / "prefer-paper-egress").is_file():
        args += ["--network", "alt-paper-egress-verified"]
    for key, value in dict(
        ENVIRONMENT="paper",
        TRADING_MODE="PAPER",
        BOT_MODE="PAPER" if role == "executor" else "DISABLED",
        MOMENTUM_VALIDATION_WORKER=str(role == "executor"),
        PAPER_AUTO_APPROVE="false",
        MOMENTUM_PAPER_AUTO="false",
        POSTFILL_PAPER_ENABLED="false",
        MOMENTUM_STANDING_PAPER=str(role != "reader"),
        MOMENTUM_VALIDATION_ACCOUNT_ID=native,
        INSTALLATION_ID="local-strategy-shadow",
        OWNER_SUBJECT="local-shadow-owner",
        PAPER_EXECUTOR_IMAGE=image,
        POSTGRES_HOST=DB,
        POSTGRES_DB="observer",
        POSTGRES_USER="alt_paper_" + role,
        PAPER_CLI_UNTIL_DISABLED=str((ROOT / "permit-until-disabled").is_file()),
    ).items():
        args += ["-e", f"{key}={value}"]
    market = [
        (NETWORK + "-" + k.lower().replace("_", "-"), k)
        for k in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY", "ALPACA_EXPECTED_ACCOUNT_NUMBER")
    ]
    for name, target in [(f"alt-paper-{role}-db", "POSTGRES_PASSWORD")] + ([] if stop else market):
        args += ["--secret", name + ",type=env,target=" + target]
    if role == "control":
        if admin:
            return args
        args += [
            "-v",
            f"{ROOT / 'owner'}:/owner:ro",
            "-v",
            f"{ROOT / 'review'}:/review:rw",
            "-e",
            "PAPER_CLI_OWNER_VERIFIER=/owner/owner.json",
        ]
    elif role == "reader":
        args += ["-v", f"{ROOT / 'readers'}:/readers:ro", "-e", "PAPER_SERVICE_KEY_DIR=/readers"]
    else:
        archive = ROOT.parent.parent / "momentum-archive"
        args += [
            "-v",
            f"{ROOT / 'executor-incidents'}:/executor-incidents:rw",
            "-e",
            "PAPER_INCIDENT_DIR=/executor-incidents",
        ]
        # Readers of these mounts cannot publish or certify reference material.
        args += [
            "-v",
            f"{ROOT / 'swing-reference'}:/swing-reference:ro",
            "-e",
            "MOMENTUM_SWING_REFERENCE_STORE=/swing-reference",
        ]
        pin = ROOT / "statement-public.hex"
        if pin.exists():
            pub = pin.read_text().strip()
            if len(bytes.fromhex(pub)) != 32:
                raise ValueError("INVALID_STATEMENT_PUBLIC_KEY")
            args += [
                "-v",
                f"{ROOT / 'cost-statements'}:/cost-statements:ro",
                "-e",
                "PAPER_COST_STATEMENT_DIR=/cost-statements",
                "-e",
                "PAPER_COST_STATEMENT_PUBLIC_KEY=" + pub,
            ]
        args += [
            "-v",
            f"{archive}:/momentum-archive:ro",
            "-e",
            "ALT_MOM_SCAN_ARCHIVE=/momentum-archive",
        ]
    return args


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for cmd in ("enroll", "enable", "freeze"):
        sub.add_parser(cmd)
    p = sub.add_parser("preview")
    for flag in ("swing", "market-fallback", "until-disabled"):
        p.add_argument("--" + flag, action="store_true")
    sub.add_parser("disable").add_argument("grant")
    args = parser.parse_args()
    if not os.isatty(0) or not os.isatty(1):
        parser.error("Run in the authenticated owner's private interactive local terminal.")
    desk, n = binding()
    image = (ROOT / "image").read_text().strip()
    if args.cmd == "enroll":
        # This mount is NEVER writable by worker, reader or routine CLI.
        command = [
            "run",
            "--rm",
            "-it",
            "--network=none",
            "--read-only",
            "--cap-drop=all",
            "-v",
            f"{ROOT / 'owner'}:/owner:rw",
            image,
            "python",
            "-m",
            "scripts.paper_credentials",
            "--dir",
            "/owner",
            "owner-verifier",
            "--native",
            n,
            "--owner",
            "local-shadow-owner",
        ]
    else:
        base = ["run", "--rm", "-it", *args_for("control", n, image), image]
        ctl = ["python", "-m", "scripts.validation_control"]
        if args.cmd == "preview":
            # TTY stays attached to the human for getpass; JSON is written
            # privately inside the mounted review directory.
            code = (
                "import contextlib,runpy,sys,os;os.umask(0o077);"
                "sys.argv=['validation_control',*sys.argv[1:]];"
                "f=open('/review/preview.new','x');"
                "ctx=contextlib.redirect_stdout(f);ctx.__enter__();"
                "runpy.run_module('scripts.validation_control',run_name='__main__');"
                "f.close();os.replace('/review/preview.new','/review/preview.json')"
            )
            (ROOT / "review" / "preview.new").unlink(missing_ok=True)
            command = (
                base
                + ["python", "-c", code, "owner-preview", "--desk", desk]
                + [
                    "--" + k.replace("_", "-")
                    for k in ("swing", "market_fallback", "until_disabled")
                    if getattr(args, k)
                ]
            )
            subprocess.run(["podman", *command], check=True)
            preview = json.loads((ROOT / "review" / "preview.json").read_text())
            print(json.dumps(preview, indent=2))
            return
        command = base + ctl + ["owner-" + args.cmd]
        if args.cmd == "enable":
            command += ["/review/preview.json"]
            worker = "alpharadar-standing-paper-worker"
            if "sha256:" + capture("inspect", worker, "--format", "{{.Image}}") != image:
                parser.error("Worker image differs from reviewed control release.")
            # A failed or ambiguous control response never starts the worker.
            # The CLI returns zero only after the exact grant transaction commits.
            subprocess.run(["podman", *command], check=True)
            try:
                subprocess.run(["podman", "start", worker], check=True)
            except subprocess.CalledProcessError:
                parser.exit(
                    1,
                    "Grant committed; worker start not confirmed. Inspect status before retrying.\n",
                )
            return
        if args.cmd == "disable":
            command += ["--desk", desk, "--grant", args.grant]
    os.execvp("podman", ["podman", *command])


if __name__ == "__main__":
    main()
