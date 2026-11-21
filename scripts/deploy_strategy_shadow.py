"""Local read-only scheduled Strategy integration. Reuse observer DB/market read access."""

import os
import plistlib
import secrets
import subprocess
import sys
from pathlib import Path

from scripts.deploy_basic_observer import NAME as OBSERVER
from scripts.deploy_basic_observer import pod

NAME = "alpharadar-strategy-shadow"
IMAGE = "localhost/alpharadar-strategy-shadow:0040-momentum-risk"


def approval_signer():
    """Persist the Paper countersigner in Podman secrets. No export to the worker."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    root = Path.home() / ".local/share/alpharadar/paper-momentum"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    pubfile = root / "approval-public.hex"
    name = "alpharadar-alt-mom-paper-approval-v1"
    if pod("secret", "exists", name, check=False).returncode:
        if pubfile.exists():
            raise ValueError("Review missing signing secret before rotation")
        key = Ed25519PrivateKey.generate()
        pod(
            "secret",
            "create",
            name,
            "-",
            data=key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
        with pubfile.open("x") as f:
            f.write(key.public_key().public_bytes_raw().hex())
    public = pubfile.read_text().strip()
    if len(bytes.fromhex(public)) != 32:
        raise ValueError("Invalid Paper verification key")
    return name, public


def main(*, frozen_image=None):
    global IMAGE
    if frozen_image:
        # This deployment only updates an already bound installation; it must
        # never bootstrap an account, create an approval, or start a dispatcher.
        if not frozen_image.startswith("localhost/alpharadar-existing-frozen:"):
            raise ValueError("Expected a local frozen build")
        result = pod(
            "exec",
            OBSERVER + "-db",
            "psql",
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "observer",
            "-d",
            "observer",
            "-c",
            "select gate_status,(select count(*) from momentum_run_positions),"
            "(select count(*) from momentum_writes),(select count(*) from momentum_ranked_openings) "
            "from trading_gates where environment='paper' and installation_id='local-strategy-shadow'",
        )
        if result.stdout.strip() != b"FROZEN|0|0|0":
            raise ValueError("Frozen idle installation required")
        IMAGE = frozen_image

    def bind(name, target):
        return ["--secret", name + ",type=env,target=" + target]

    def managed_secret(suffix, target, value):
        name = NAME + "-" + suffix
        if pod("secret", "exists", name, check=False).returncode:
            if not value:
                raise ValueError("Missing " + target)
            pod("secret", "create", name, "-", data=value.encode())
        return bind(name, target)

    common = [
        "-e",
        "ENVIRONMENT=paper",
        "-e",
        "TRADING_MODE=PAPER",
        "-e",
        "BOT_MODE=DISABLED",
        "-e",
        "INSTALLATION_ID=local-strategy-shadow",
        "-e",
        "OWNER_SUBJECT=local-shadow-owner",
        "-e",
        f"POSTGRES_HOST={OBSERVER}-db",
        "-e",
        "POSTGRES_DB=observer",
        "-e",
        "POSTGRES_USER=observer",
        "-e",
        "ALPACA_CONNECT_TIMEOUT_SECONDS=10",
        "-e",
        "STRATEGY_AGENT_ORIGIN=http://127.0.0.1:8000",
        *bind(OBSERVER + "-postgres-password", "POSTGRES_PASSWORD"),
    ]
    for suffix, target in [("enqueue", "STRATEGY_SERVICE_KEY"), ("result", "STRATEGY_RESULT_KEY")]:
        common += managed_secret(suffix, target, secrets.token_urlsafe(48))
    archive = Path.home() / ".local/share/alpharadar/momentum-archive"
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    common += [
        "-v",
        f"{archive}:/momentum-archive:ro",
        "-e",
        "ALT_MOM_SCAN_ARCHIVE=/momentum-archive",
    ]
    market = []
    for k in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY", "ALPACA_EXPECTED_ACCOUNT_NUMBER"):
        market += bind(OBSERVER + "-" + k.lower().replace("_", "-"), k)
    desk = managed_secret("desk", "DESK_ASSERTION_SECRET", secrets.token_urlsafe(48))
    profile = Path.home() / ".local/share/alpharadar/hermes-strategy"
    config = dict(l.split("=", 1) for l in (profile / "strategy.env").read_text().splitlines())
    if config.get("HERMES_API_URL") != "http://127.0.0.1:18642/v1":
        raise ValueError("Expected native Hermes")
    f = profile / "claim.env"
    if not f.exists():
        with os.fdopen(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            out.write(
                "STRATEGY_NATIVE_CLAIM_KEY=" + secrets.token_urlsafe(48) + "\n"
                "STRATEGY_AGENT_ORIGIN=http://127.0.0.1:18849\n"
                "ENVIRONMENT=paper\nTRADING_MODE=PAPER\nBOT_MODE=DISABLED\n"
                "INSTALLATION_ID=local-strategy-shadow\nOWNER_SUBJECT=local-shadow-owner\n"
            )
    if f.stat().st_mode & 0o077:
        raise ValueError("Expected owner-only claim file")
    key = dict(l.split("=", 1) for l in f.read_text().splitlines())["STRATEGY_NATIVE_CLAIM_KEY"]
    from hashlib import sha256

    api_claim = managed_secret(
        "local-claim-" + sha256(key.encode()).hexdigest()[:16], "STRATEGY_NATIVE_CLAIM_KEY", key
    )
    common += ["-e", "STRATEGY_NATIVE_CONSUMER=true"]
    harness = ["-e", "HERMES_MODEL=" + config["HERMES_MODEL"]]
    net = ["--network", OBSERVER, "--network", "podman"]
    signing_secret, public = approval_signer()
    pod("run", "--rm", *net, *common, IMAGE, "alembic", "upgrade", "head")
    from datetime import date

    pod(
        "run",
        "--replace",
        "-d",
        "--restart",
        "unless-stopped",
        "--name",
        NAME + "-momentum-feed",
        "--network",
        "podman",
        "-e",
        "ENVIRONMENT=paper",
        "-e",
        "TRADING_MODE=PAPER",
        "-e",
        "BOT_MODE=DISABLED",
        *market,
        "-v",
        f"{archive}:/archive:rw",
        IMAGE,
        "python",
        "-m",
        "scripts.capture_momentum_session",
        str(date.today()),
        "/archive",
        "--watch",
    )
    # Recreate the worker's shared network namespace only after stopping its process.
    if not pod("container", "exists", NAME + "-worker", check=False).returncode:
        pod("rm", "-f", NAME + "-worker")
    pod(
        "run",
        "--replace",
        "-d",
        "--name",
        NAME + "-api",
        *net,
        *common,
        *desk,
        *api_claim,
        "--secret",
        signing_secret + ",target=momentum.pem,mode=0400",
        "-e",
        "MOMENTUM_PAPER_SIGNING_FILE=/run/secrets/momentum.pem",
        "-e",
        "MOMENTUM_PAPER_VERIFY_KEY=" + public,
        *market,
        "-p",
        "127.0.0.1:18849:8000",
        "-e",
        "API_HOST=0.0.0.0",
        "--health-cmd",
        "python -c \"import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health')\"",
        "--health-interval",
        "3s",
        IMAGE,
    )
    pod("wait", "--condition", "healthy", NAME + "-api")
    bootstrap = """
import json,time,urllib.request as u
from jose import jwt
from app.config import settings as s
n=int(time.time());token=jwt.encode(dict(sub=s.OWNER_SUBJECT,scope=s.gate_scope,mode='PAPER',
 iss=s.DESK_ISSUER,aud=s.DESK_AUDIENCE,iat=n,exp=n+90),s.DESK_ASSERTION_SECRET,algorithm='HS256')
def call(path,method='GET',body=None,key='read'):
 req=u.Request('http://127.0.0.1:8000/api/v1/'+path,method=method,
  data=json.dumps(body).encode() if body else None,headers={'Authorization':'Bearer '+token,
  'Content-Type':'application/json','Idempotency-Key':key})
 return json.load(u.urlopen(req,timeout=30))
a=call('accounts','POST',dict(alias='Strategy research',provider='ALPACA',method='BROKER_READ',accountType='TAXABLE'),'shadow-account-v1')
p='trading/accounts/'+a['accountId']+'/strategy'
cur=call(p)['activation']
if not cur:
 call(p,'PUT',dict(strategyVersion='ALT-MOM-01.1.0.0',enabled=True,expectedRevision=0),'momentum-initial-v1')
print(call(p)['activation']['executionStatus'])
"""
    if not frozen_image:
        print(
            pod("exec", "-i", NAME + "-api", "python", "-", data=bootstrap.encode())
            .stdout.decode()
            .strip()
        )
    pod(
        "run",
        "-d",
        "--name",
        NAME + "-worker",
        "--network",
        "container:" + NAME + "-api",
        *common,
        *market,
        *harness,
        IMAGE,
        "python",
        "-m",
        "app.strategy_agent_worker",
    )
    label = "local.alpharadar.strategy-consumer"
    # The only worker with order transport enabled. No desk/owner/server signing
    # secret mounted. Empty reviewed RELEASES and absent owner grants fail closed.
    pod(
        "run",
        "--replace",
        "-d",
        "--restart",
        "unless-stopped",
        "--name",
        "alpharadar-momentum-paper-executor",
        *net,
        "-e",
        "ENVIRONMENT=paper",
        "-e",
        "TRADING_MODE=PAPER",
        "-e",
        "BOT_MODE=DISABLED" if frozen_image else "BOT_MODE=PAPER",
        "-e",
        "POSTFILL_PAPER_ENABLED=false" if frozen_image else "POSTFILL_PAPER_ENABLED=true",
        "-e",
        "PAPER_AUTO_APPROVE=false",
        "-e",
        "INSTALLATION_ID=local-strategy-shadow",
        "-e",
        "OWNER_SUBJECT=local-shadow-owner",
        "-e",
        f"POSTGRES_HOST={OBSERVER}-db",
        "-e",
        "POSTGRES_DB=observer",
        "-e",
        "POSTGRES_USER=observer",
        *bind(OBSERVER + "-postgres-password", "POSTGRES_PASSWORD"),
        *market,
        "-e",
        "MOMENTUM_PAPER_VERIFY_KEY=" + public,
        "-e",
        "ALT_MOM_SCAN_ARCHIVE=/momentum-archive",
        "-v",
        f"{archive}:/momentum-archive:ro",
        IMAGE,
        "python",
        *(
            [
                "-c",
                "import asyncio; from app.services.momentum_risk import monitor; asyncio.run(monitor())",
            ]
            if frozen_image
            else ["-m", "app.momentum_worker"]
        ),
    )
    target = f"gui/{os.getuid()}"
    plist = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    plist.write_bytes(
        plistlib.dumps(
            dict(
                Label=label,
                ProgramArguments=[
                    sys.executable,
                    "-m",
                    "app.native_strategy_consumer",
                    "--profile",
                    str(profile),
                ],
                WorkingDirectory=str(Path(__file__).resolve().parents[1]),
                RunAtLoad=True,
                KeepAlive=True,
                ThrottleInterval=10,
                StandardErrorPath=str(profile / "consumer.log"),
            )
        )
    )
    subprocess.run(["launchctl", "bootout", target + "/" + label], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", target, str(plist)], check=True)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--frozen-image")
    main(frozen_image=parser.parse_args().frozen_image)
