"""AR-004: host-only prospective risk capture, independent of executor and entry permission.

The existing desk API is the authenticated GET reader. Its fixed snippet
returns a canonical minute, never credentials. The only writer is a separate
socket login with one narrowly scoped append function, no trading privileges.
"""

import base64
import json
import re
import subprocess
from datetime import UTC, datetime

DB = "alpharadar-basic-observe-db"
API = "alpharadar-strategy-shadow-api"
ROLE = "alt_paper_minute_observer"

READ = """
import asyncio,json,sys
from datetime import datetime,UTC,time
from app.research import alt_mom as m
from app.research.decisions import digest
from app.services.validation_book import account_sample
from app.services.standing_sleeve import raw_sample,raw_id
from app.config import settings
async def read():
    s,d,n,ref,base=json.load(sys.stdin)
    if (settings.ENVIRONMENT!='paper' or settings.TRADING_MODE!='PAPER' or settings.BOT_MODE!='DISABLED'
        or settings.gate_scope!=s or s!='paper:local-strategy-shadow' or not n.endswith('7e7f')
        or ref!=digest(base) or base['native']!=n
        or base['riskEpoch']!='PILOT_RISK_EPOCH_PROTECTED_LEGACY_V1'):
        raise ValueError('OBSERVER_BINDING_CHANGED')
    now=datetime.now(UTC);local=now.astimezone(m.ET)
    close=m.schedule(local.date(),local.date()).get(local.date())
    if not close or not datetime.combine(local.date(),time(9,30),m.ET)<=now<close:return {}
    book=await account_sample(n);at=book['at'];end=datetime.now(UTC)
    if book['native']!=n or at>=close or at<now or at.replace(second=0,microsecond=0)!=now.replace(second=0,microsecond=0):
        raise ValueError('OBSERVER_CLOCK_OR_ACCOUNT_CHANGED')
    return dict(id=raw_id(s,d,n,base,at),start=book['start'].isoformat(),body=raw_sample(book,base,end))
print(json.dumps(asyncio.run(read())))
"""


def run(*args, data=None):
    try:
        r = subprocess.run(
            ["podman", *args], input=data, text=True, capture_output=True, timeout=16
        )
    except subprocess.TimeoutExpired:
        raise ValueError("MINUTE_SERVICE_TIMED_OUT") from None
    if r.returncode:
        # Never log a payload or environment from a failed subprocess.
        if args[:3] == ("exec", "-i", API):
            last = r.stderr.rstrip().splitlines()[-1:] or [""]
            for code in (
                "BROKER_BOOK_CHANGED",
                "BROKER_VALUATION_MOVED",
                "BROKER_CASH_CHANGED",
                "BROKER_ECONOMIC_BOOK_CHANGED",
                "BROKER_OPEN_ORDER_LIST_INCOMPLETE",
                "BROKER_SNAPSHOT_TIMEOUT",
                "BROKER_TRADING_SUSPENDED",
                "CASH_NOT_RECONCILED",
                "OBSERVER_CLOCK_OR_ACCOUNT_CHANGED",
                "SLEEVE_MINUTE_SAMPLE_STALE",
                "OBSERVER_BINDING_CHANGED",
                "ALPACA_READ_TRANSPORT_UNAVAILABLE",
            ):
                if re.search(r"\b" + code + r"\b", last[0]):
                    raise ValueError(code) from None
            raise ValueError("MINUTE_AUTHENTICATED_SOURCE_FAILED")
        raise ValueError("MINUTE_DATABASE_COMMAND_FAILED")
    return r.stdout.strip()


def tick():
    pg = ("exec", "-i", DB, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", ROLE, "observer")
    bound = json.loads(
        run(
            *pg,
            "-c",
            "select json_build_array(scope,desk,native,ref,baseline) from risk_capture.bound",
        )
    )
    if not isinstance(bound, list) or len(bound) != 5:
        raise ValueError("EXACT_BOUND_EPOCH_REQUIRED")
    snap = json.loads(run("exec", "-i", API, "python", "-Bc", READ, data=json.dumps(bound)))
    if not snap:
        return "MARKET_CLOSED"
    if not re.fullmatch("[0-9a-f]{64}", snap["id"]):
        raise ValueError("INVALID_MINUTE_ID")
    # Literal-quoted psql variables, no data interpolated into SQL.
    payload = base64.b64encode(json.dumps(snap, separators=(",", ":")).encode()).decode()
    result = run(
        *pg,
        data="\\set payload " + payload + "\n"
        "with packet as (select convert_from(decode(:'payload','base64'),'UTF8')::jsonb as j) "
        "select risk_capture.append_minute(j->>'id',(j->>'start')::timestamptz,j->'body') from packet;\n",
    )
    if result not in ("INSERTED", "ALREADY_RECORDED"):
        raise ValueError("UNKNOWN_APPEND_OUTCOME")
    return f"{result} {snap['body']['at']} {snap['id']}"


if __name__ == "__main__":
    print(datetime.now(UTC).isoformat(), tick(), flush=True)
