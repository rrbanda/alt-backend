"""AR-004 / BT1: resume the commissioned Podman desk, never create a grant or writer."""

import argparse
import json
import os
import subprocess
import sys
import time
from urllib.request import urlopen

DB = "alpharadar-basic-observe-db"
API = "alpharadar-strategy-shadow-api"
FEED = "alpharadar-strategy-shadow-momentum-feed"
SCAN = "alpharadar-strategy-shadow-worker"
EXEC = "alpharadar-ranked-paper-worker"
SERVICE_IMAGE = "6ff69b2a735043f06b48a0aa6e46de8ccac21e3861acf60086ab162b91166f62"
EXEC_IMAGE = "807eee01dc7bea2f0a4c1c91a21df864b8338abb8d3bc42fd1482e95767b930c"
PINS = {
    DB: "c54a696c68013b2f8f42f479e00a2b6ad24c5ef10ee31cdfb8972cec3dad7eb7",
    API: SERVICE_IMAGE,
    FEED: SERVICE_IMAGE,
    SCAN: SERVICE_IMAGE,
    EXEC: EXEC_IMAGE,
}
LABEL = "local.altoguarda.ranked-paper"


def cmd(*argv):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError(f"COMMAND_FAILED: {argv[0]} {argv[1]} (exit {result.returncode})")
    return result.stdout.strip()


def inventory():
    # Limit output at the source: container inspection can include broker secrets.
    result = {}
    for name, pin in PINS.items():
        row = cmd("podman", "inspect", "--format", "{{.Id}} {{.Image}} {{.State.Status}}", name)
        ident, image, state = row.split()
        if image != pin:
            raise ValueError(f"IMAGE_BINDING_CHANGED: {name}")
        result[name] = ident, state
    return result


def db_query(ident):
    return json.loads(
        cmd(
            "podman",
            "exec",
            "-e",
            "PGOPTIONS=-c default_transaction_read_only=on",
            ident,
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "observer",
            "observer",
            "-c",
            """with e as (select * from pilot_risk_epochs where scope='paper:local-strategy-shadow'),
        grants as (select g.id from standing_grants g join e using(scope,desk,native)
          join pilot_pending_consents c on c.ref=g.id and c.body=g.policy
          join paper_validation_epochs p on p.scope=g.scope and p.generation=g.generation
          where g.disabled_at is null and (g.expires is null or g.expires>now())
          and c.issuer='alt_paper_control' and g.policy->>'account'=e.native
          and not exists(select from pilot_pending_revocations v where v.ref=c.ref)
          and g.policy->>'mode'='PAPER' and g.policy->>'version'='ALT-MOM-01.1.0.0'
          and g.policy->>'brokerEndpoint'='https://paper-api.alpaca.markets'
          and g.policy->>'releaseImage'='sha256:"""
            + EXEC_IMAGE
            + """'),
        locks as (select l.pid from pg_locks l,e where l.locktype='advisory' and l.granted
          and l.objsubid=1 and l.classid::bigint=(hashtextextended('ranked-pilot:'||e.native,0)>>32 & 4294967295)
          and l.objid::bigint=(hashtextextended('ranked-pilot:'||e.native,0) & 4294967295))
        select json_build_object('schema',(select version_num from alembic_version),
          'boundEpochs',(select count(*) from e),'matchingGrants',(select count(*) from grants),
          'leases',(select count(*) from locks),'activeScanners',(select count(*) from
          strategy_activations a,e where a.scope=e.scope and a.account_id=e.desk and a.active
          and a.mode='PAPER' and a.version='ALT-MOM-01.1.0.0'),
          'latestScan',(select max(session) from desk_scans where scope='paper:local-strategy-shadow'
          and mode='PAPER' and result->>'status'='COMPLETE'))""",
        )
    )


def run(resume):
    services = inventory()
    # Use only the known installed containers by ID. The supervisor alone can
    # start the writer; it also handles recovery for a paused grant with exposure.
    for name in (DB, API, FEED, SCAN):
        ident, state = services[name]
        if state != "running":
            if not resume or state not in {"exited", "created", "stopped"}:
                raise ValueError(f"SERVICE_NOT_RUNNING: {name} ({state})")
            cmd("podman", "start", ident)
        if name == DB:
            for _ in range(15):
                if (
                    subprocess.run(
                        [
                            "podman",
                            "exec",
                            ident,
                            "pg_isready",
                            "-q",
                            "-U",
                            "observer",
                            "-d",
                            "observer",
                        ],
                        capture_output=True,
                        timeout=5,
                    ).returncode
                    == 0
                ):
                    break
                time.sleep(1)
            else:
                raise ValueError("DATABASE_UNAVAILABLE")
            db = db_query(ident)
            if db["schema"] != "0063_protected_legacy" or db["boundEpochs"] != 1:
                raise ValueError("DATABASE_BINDING_CHANGED")
    job = f"gui/{os.getuid()}/{LABEL}"
    cmd("launchctl", "print", job)
    if resume and services[EXEC][1] != "running":
        cmd("launchctl", "kickstart", job)
    for _ in range(20 if resume else 1):
        db = db_query(services[DB][0])
        running = cmd("podman", "inspect", "--format", "{{.State.Status}}", services[EXEC][0])
        if db["matchingGrants"] != 1:
            raise ValueError("NO_ACTIVE_MATCHING_OWNER_GRANT")
        if running == "running" and db["leases"] == 1:
            break
        if resume:
            time.sleep(1)
    else:
        raise ValueError("EXECUTOR_OR_LEASE_UNAVAILABLE")
    if db["activeScanners"] != 1:
        raise ValueError("SCAN_ACTIVATION_MISSING")
    for attempt in range(3 if resume else 1):
        try:
            with urlopen("http://127.0.0.1:18849/api/v1/health", timeout=5) as response:
                if json.load(response) != {"status": "UP"}:
                    raise ValueError("API_UNHEALTHY")
            break
        except OSError:
            if not resume or attempt == 2:
                raise ValueError("API_UNAVAILABLE") from None
            time.sleep(1)
    return {"stack": "RUNNING", "executorImage": "sha256:" + EXEC_IMAGE, **db}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["up", "status"])
    try:
        print(json.dumps(run(parser.parse_args().action == "up"), sort_keys=True))
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"Paper stack check failed: {exc}")
