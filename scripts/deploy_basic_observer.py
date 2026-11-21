"""AR-001/006: install the read-only Basic observer on the local Podman machine.

Requires environment credentials once for Podman secrets. No order gateway or
approval signer is started. Keep the machine awake for the market-session run.
"""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path.home() / ".local/share/alpharadar/alpaca-paper/basic-observer"
NAME = "alpharadar-basic-observe"
IMAGE = "localhost/alpharadar-basic-observe:0026-dynamic-universe"


def pod(*args, data=None, check=True):
    result = subprocess.run(["podman", *args], input=data, capture_output=True, check=False)
    if check and result.returncode:
        raise RuntimeError(
            f"podman {args[0]} failed ({result.returncode}): " + result.stderr.decode()[-400:]
        )
    return result


def secret(key, value):
    name = f"{NAME}-{key.lower().replace('_', '-')}"
    if pod("secret", "exists", name, check=False).returncode:
        if not value:
            raise ValueError(f"Missing {key}")
        pod("secret", "create", name, "-", data=value.encode())
    return ["--secret", f"{name},type=env,target={key}"]


BOOTSTRAP = r"""
import json,time,sys,urllib.request
from jose import jwt
from app.config import settings
now=int(time.time())
token=jwt.encode(dict(sub=settings.OWNER_SUBJECT,scope=settings.gate_scope,mode="PAPER",
    iss=settings.DESK_ISSUER,aud=settings.DESK_AUDIENCE,iat=now,exp=now+90),settings.DESK_ASSERTION_SECRET,algorithm="HS256")
def call(path,method="GET",body=None,key=None):
    hdr={"Authorization":"Bearer "+token,"Content-Type":"application/json"}
    if key:hdr["Idempotency-Key"]=key
    req=urllib.request.Request("http://127.0.0.1:8000/api/v1"+path,method=method,
        data=json.dumps(body).encode() if body is not None else None,headers=hdr)
    with urllib.request.urlopen(req,timeout=30) as r:return json.load(r)
status_only="--status" in sys.argv
if status_only:
    accounts=[a for a in call("/accounts")["items"]
              if a["alias"]=="Local Basic Observer" and a["mode"]=="PAPER"]
    if len(accounts)!=1:raise ValueError("Local observer binding unavailable")
    a=accounts[0]
else:
    a=call("/accounts","POST",dict(alias="Local Basic Observer",provider="ALPACA",
        accountType="TAXABLE",method="BROKER_READ"),"basic-local-account-v1")
path="/trading/accounts/"+a["accountId"]+"/strategy"
prior=call(path)["activation"];version="STRAT-002-SEC-EPS-YOY.basic-iex-v1"
if not status_only and prior is None:
    call(path,"PUT",dict(strategyVersion=version,enabled=True,expectedRevision=0),"basic-local-scan-v1")
current=call(path)
assert current["activation"]["strategyVersion"]==version
print(json.dumps(dict(version=version,active=current["activation"]["enabled"],
    authority=current["activation"]["executionAuthority"],schedule=current["activation"]["schedule"],
    runs=[dict(session=r["session"],status=r["status"],reasonCodes=r["reasons"],
        outcomes=[dict(symbol=d["symbol"],state=d["state"],reasons=d["reasonCodes"])
                  for d in r["orderDecisions"]]) for r in current["runs"][:2]])))
"""


def main():
    if sys.argv[1:] == ["--status"]:
        from datetime import UTC, datetime

        report = json.loads(
            pod(
                "exec", "-i", NAME + "-api", "python", "-", "--status", data=BOOTSTRAP.encode()
            ).stdout
        )
        report["observedAt"] = datetime.now(UTC).isoformat()
        path = ROOT / "receipts" / (datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + ".json")
        path.write_text(json.dumps(report, indent=2))
        path.chmod(0o600)
        print(report, path)
        return
    # No credentials enter the image build context, argv, files in the checkout or logs.
    for sub in ("receipts",):
        (ROOT / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    if pod("network", "exists", NAME, check=False).returncode:
        pod("network", "create", NAME)
    vol = NAME + "-pgdata"
    if pod("volume", "exists", vol, check=False).returncode:
        pod("volume", "create", vol)
    db_secret = secret("POSTGRES_PASSWORD", secrets.token_urlsafe(32))
    auth = secret("DESK_ASSERTION_SECRET", secrets.token_urlsafe(48))
    creds = sum(
        (
            secret(k, os.environ.get(k))
            for k in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY", "ALPACA_EXPECTED_ACCOUNT_NUMBER")
        ),
        [],
    )
    common = ["--network", NAME, "--label", f"org.alpharadar.deployment={NAME}"]
    env = [
        "-e",
        "ENVIRONMENT=paper",
        "-e",
        "TRADING_MODE=PAPER",
        "-e",
        "BOT_MODE=DISABLED",
        "-e",
        "SEC_FILING_SOURCE=NASDAQ_MIRROR",
        "-e",
        "POSTFILL_PAPER_ENABLED=false",
        "-e",
        "PAPER_PROBE_MAX_USD=0",
        "-e",
        "INSTALLATION_ID=local-basic-observer",
        "-e",
        "OWNER_SUBJECT=local-basic-owner",
        "-e",
        f"POSTGRES_HOST={NAME}-db",
        "-e",
        "POSTGRES_USER=observer",
        "-e",
        "POSTGRES_DB=observer",
    ]

    def start(tag, opts):
        cname = NAME + "-" + tag
        if not pod("container", "exists", cname, check=False).returncode:
            label = pod(
                "inspect", "--format", '{{index .Config.Labels "org.alpharadar.deployment"}}', cname
            )
            if label.stdout.decode().strip() != NAME:
                raise ValueError("Existing container belongs to another installation")
            if (
                tag == "db"
                or pod("inspect", "--format", "{{.Image}}", cname).stdout.strip()
                == pod("image", "inspect", "--format", "{{.Id}}", IMAGE).stdout.strip()
            ):
                pod("start", cname)
                return
            # Recreate only our stateless application container, never its database.
            pod("stop", cname)
            pod("rm", cname)
        net = ["--network", "podman"] if tag in {"api", "scanner", "observer"} else []
        pod("run", "-d", "--restart", "unless-stopped", "--name", cname, *common, *net, *opts)

    start(
        "db",
        [
            *db_secret,
            "-e",
            "POSTGRES_DB=observer",
            "-e",
            "POSTGRES_USER=observer",
            "-v",
            vol + ":/var/lib/postgresql/data",
            "--health-cmd",
            "pg_isready -U observer -d observer",
            "--health-interval",
            "2s",
            "--health-retries",
            "20",
            "docker.io/library/postgres:16-alpine",
        ],
    )
    pod("wait", "--condition", "healthy", NAME + "-db")
    pod("run", "--rm", *common, *db_secret, *env, IMAGE, "alembic", "upgrade", "head")
    start(
        "api",
        [
            *db_secret,
            *auth,
            *creds,
            *env,
            "-p",
            "127.0.0.1:18847:8000",
            "-e",
            "API_HOST=0.0.0.0",
            "--health-cmd",
            "python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/openapi.json')\"",
            "--health-interval",
            "3s",
            "--health-retries",
            "20",
            IMAGE,
        ],
    )
    pod("wait", "--condition", "healthy", NAME + "-api")
    print(pod("exec", "-i", NAME + "-api", "python", "-", data=BOOTSTRAP.encode()).stdout.decode())
    start(
        "scanner",
        [
            *db_secret,
            *env,
            "-e",
            "SEC_FILING_SOURCE=NASDAQ_MIRROR",
            IMAGE,
            "python",
            "-m",
            "app.strategy_worker",
        ],
    )
    start(
        "observer",
        [
            *db_secret,
            *creds,
            *env,
            "-e",
            "BASIC_OBSERVER_ENABLED=true",
            IMAGE,
            "python",
            "-m",
            "app.basic_observer",
        ],
    )
    print("Local read-only workers started. SEC source: PostgreSQL sec_batches.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError) as e:
        sys.exit(str(e))
