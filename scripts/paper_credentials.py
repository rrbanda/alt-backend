"""Offline deployment-admin provisioning. No DB connection or trade authority."""

import argparse
import getpass
import hashlib
import json
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from app.services.paper_credentials import READS


def write(path, body):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dir", type=Path, required=True)
    sub = p.add_subparsers(dest="action", required=True)
    en = sub.add_parser("owner-verifier")
    en.add_argument("--native", type=UUID, required=True)
    en.add_argument("--owner", required=True)
    issue = sub.add_parser("issue-read")
    issue.add_argument("--native", type=UUID, required=True)
    issue.add_argument("--scope", action="append", choices=sorted(READS), required=True)
    issue.add_argument("--days", type=int, choices=range(1, 91), default=7)
    issue.add_argument(
        "--deliver-to", type=Path, required=True, help="New private file outside verifier directory"
    )
    sub.add_parser("revoke-read").add_argument("id", type=UUID)
    a = p.parse_args()
    d = a.dir
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    if d.is_symlink() or d.stat().st_uid != os.geteuid() or d.stat().st_mode & 0o077:
        sys.exit("Private operator directory required")
    scope = "paper:local-strategy-shadow"
    if a.action == "revoke-read":
        (d / (a.id.hex + ".json")).unlink()
        return
    if a.action == "owner-verifier":
        if not sys.stdin.isatty():
            sys.exit("Owner terminal required")
        phrase = getpass.getpass("New dedicated Paper owner passphrase: ")
        if len(phrase) < 16 or len(phrase.encode()) > 256 or phrase != getpass.getpass("Confirm: "):
            sys.exit("Passphrase invalid or confirmation failed")
        salt = secrets.token_bytes(16)
        verifier = hashlib.scrypt(
            phrase.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 2**20, dklen=32
        )
        write(
            d / "owner.json",
            json.dumps(
                dict(
                    type="PAPER_CLI_OWNER_V1",
                    native=str(a.native),
                    owner=a.owner,
                    scope=scope,
                    salt=salt.hex(),
                    verifier=verifier.hex(),
                )
            ),
        )
        print("Verifier created. No grant created.")
        return
    if a.deliver_to.resolve().is_relative_to(d.resolve()):
        sys.exit("Deliver outside verifier directory")
    ident = uuid4().hex
    key = "arread_" + ident + "." + secrets.token_hex(32)
    now = datetime.now(UTC)
    write(a.deliver_to, key + "\n")
    write(
        d / (ident + ".json"),
        json.dumps(
            dict(
                type="SERVICE_READ_V1",
                id=ident,
                scope=scope,
                native=str(a.native),
                permissions=sorted(set(a.scope)),
                issued=now.isoformat(),
                expires=(now + timedelta(days=a.days)).isoformat(),
                hash=hashlib.sha256(key.encode()).hexdigest(),
            )
        ),
    )
    print("Issued read key ID:", ident)


if __name__ == "__main__":
    main()
