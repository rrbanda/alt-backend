"""Dedicated local Podman owner review/approval. Preview has no trading authority."""

import argparse
import asyncio
import json
import os
import subprocess
from pathlib import Path


async def inside(args):
    from app.database import async_session_factory
    from app.services import spy_smoke as smoke

    if args.command == "worker":
        await smoke.run()
        return
    async with async_session_factory.begin() as db:
        if args.command in ("terms", "policy-terms"):
            b = await (
                smoke.policy(db, args.desk)
                if args.command == "policy-terms"
                else smoke.terms(db, args.desk)
            )
            print(json.dumps({"body": b, "ref": smoke.digest(b)}))
        elif args.command == "consent":
            b = json.loads(Path("/review-ticket").read_text())
            await smoke.approve(db, b, args.ref)
            print("Single-use SPY approval committed for Paper …" + b["native"][-4:])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "preview",
            "preview-policy",
            "approve",
            "worker",
            "terms",
            "policy-terms",
            "consent",
        ],
    )
    parser.add_argument("--ref")
    parser.add_argument("--desk")
    a = parser.parse_args()
    if a.command in {"worker", "terms", "policy-terms", "consent"}:
        asyncio.run(inside(a))
        return
    from scripts.local_standing_control import ROOT, args_for, capture
    from scripts.alt_mom_admin import private
    import re

    os.umask(0o077)
    private(ROOT, True)
    f = ROOT / "spy-smoke-binding.json"
    private(f)
    b = json.loads(f.read_text())
    worker = "alpharadar-spy-smoke-worker"
    if (
        "sha256:" + capture("inspect", worker, "--format", "{{.Image}}") != b["image"]
        or capture("inspect", worker, "--format", "{{.State.Status}}") != "created"
    ):
        raise ValueError("SPY_WORKER_ALREADY_USED_OR_CHANGED")
    args = ["podman", "run", "--rm", *args_for("control", b["native"], b["image"], admin=True)]
    cmd = [b["image"], "python", "-B", "-m", "scripts.spy_smoke"]
    if a.command in {"preview", "preview-policy"}:
        bounded = a.command == "preview-policy"
        rv = json.loads(
            subprocess.check_output(
                [*args, *cmd, "policy-terms" if bounded else "terms", "--desk", b["desk"]]
            )
        )
        t = rv["body"]
        path = ROOT / ("spy-review-" + rv["ref"] + ".json")
        if path.exists():
            private(path)
            if json.loads(path.read_text()) != t:
                raise ValueError("REVIEW_CONFLICT")
        else:
            with path.open("x") as fp:
                json.dump(t, fp)
        print(
            json.dumps(
                {
                    k: t[k]
                    for k in (
                        ("symbol", "maxLimit", "maxRisk", "windows", "expires")
                        if bounded
                        else ("symbol", "limit", "stop", "target", "quoteAt", "expires")
                    )
                }
                | {"ref": rv["ref"]}
            )
        )
        return
    if not re.fullmatch("[a-f0-9]{64}", a.ref or ""):
        raise ValueError("EXACT_REVIEW_REQUIRED")
    path = ROOT / ("spy-review-" + a.ref + ".json")
    private(path)
    subprocess.run(
        [*args, "-v", f"{path}:/review-ticket:ro", *cmd, "consent", "--ref", a.ref], check=True
    )
    subprocess.run(["podman", "start", worker], check=True)


if __name__ == "__main__":
    main()
