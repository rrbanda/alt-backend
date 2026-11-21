"""AR-002/004: fixed-host GETs and a pre-enrollment PostgreSQL reconciliation receipt."""

import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
from uuid import UUID


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def compare(positions, rows, cash, equity):
    units, held = defaultdict(D), {}
    movement = market = D(0)
    supported = True
    for p in positions:
        UUID(p["asset_id"])
        symbol = p["symbol"]
        if symbol in held or p["side"] != "long" or D(p["qty"]) <= 0:
            raise ValueError("Unsupported position")
        held[symbol] = D(p["qty"])
        market += D(p["market_value"])
    for r in rows:
        kind = r["activity_type"]
        if kind == "FILL" and r["side"] in ("buy", "sell"):
            qty = D(r["qty"]) * (1 if r["side"] == "buy" else -1)
            units[r["symbol"]] += qty
            movement -= qty * D(r["price"])
        elif kind in {"CSD", "CSW", "JNLC", "FEE", "FEE_REG", "FEE_TAF", "DIV", "INT"}:
            movement += D(r["net_amount"])
        else:
            supported = False
    return dict(
        positionsMatchReturnedActivity=supported and held == {k: v for k, v in units.items() if v},
        cashMatchesReturnedActivity=supported and cash == movement,
        cashPlusPositionsMatchesEquity=cash + market == equity,
    )


STORE = """
import asyncio,json,sys
from datetime import UTC,datetime,timedelta
from decimal import Decimal as D,localcontext
from hashlib import sha256
from sqlalchemy import select
from uuid import uuid4
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.book_snapshot import BookSnapshot
from app.models.holding import Holding
from app.models.reconciliation import Reconciliation
async def store():
    if settings.gate_scope!='paper:paper-conformance-local' or settings.TRADING_MODE!='PAPER':
        raise ValueError('Expected paper conformance installation')
    data=json.load(sys.stdin)
    key=str(uuid4())
    async with async_session_factory.begin() as db:
        acct=await db.scalar(select(Account).where(Account.scope==settings.gate_scope,
            Account.broker_account_ref==data['nativeAccountRef'],Account.provider=='ALPACA',
            Account.method=='BROKER_READ',Account.disconnected_at.is_(None)).with_for_update())
        at=datetime.fromisoformat(data['seenAt'])
        now=datetime.now(UTC)
        checks=data['summary']
        if acct and all(checks[k] is True for k in ('positionsMatchReturnedActivity',
            'cashMatchesReturnedActivity','cashPlusPositionsMatchesEquity')) and (
            timedelta(0)<=now-at<timedelta(seconds=60)):
            book_id=sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
            source='ALPACA_PAPER_RECONCILED_BOOK'
            prior=(await db.scalars(select(BookSnapshot).where(BookSnapshot.account_id==acct.id,
                BookSnapshot.scope==acct.scope,BookSnapshot.superseded_by.is_(None))
                .with_for_update())).one_or_none()
            if prior and (prior.source_id!=source or at<=prior.as_of_utc):
                raise ValueError('Conflicting prior book')
            book=BookSnapshot(id=book_id,scope=acct.scope,account_id=acct.id,source_id=source,
                file_digest=book_id,snapshot_type='FULL',as_of_utc=at,received_utc=now,
                effective_utc=at,control_total=D(data['equity']),matched=True)
            db.add(book)
            await db.flush()
            for pos in data['positions']:
                db.add(Holding(id=str(uuid4()),scope=acct.scope,account_id=acct.id,
                    instrument_id=pos['asset_id'],display_ticker=pos['symbol'],quantity=D(pos['qty']),
                    cost_basis=D(pos['avg_entry_price']),as_of_utc=at,source_id=book_id))
            if prior:prior.superseded_by=book_id
            acct.sync_status='SYNCED'
            data['matchedBook']=book_id
            data['unresolved']=['CURRENT_RISK_RELEASE_REQUIRED']
        db.add(Reconciliation(id=key,scope=settings.gate_scope,
            account_id=acct.id if acct else None,status='COMPLETED',
            completed_at=datetime.now(UTC),result=json.dumps(data)))
    print(key)
asyncio.run(store())
"""


def observe():
    if (
        os.environ.get("BOT_MODE") != "DISABLED"
        or os.environ.get("INSTALLATION_ID") != "local-basic-observer"
        or os.environ.get("ENVIRONMENT") != "paper"
        or os.environ.get("TRADING_MODE") != "PAPER"
    ):
        raise ValueError("Expected read-only paper observer")
    http = urllib.request.build_opener(NoRedirect())

    def get(path, **params):
        url = "https://paper-api.alpaca.markets/v2/" + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(
            url,
            headers={
                "APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"],
                "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"],
            },
        )
        with http.open(req, timeout=15) as res:
            return json.load(res)

    start = get("account")
    if (
        start["account_number"] != os.environ["ALPACA_EXPECTED_ACCOUNT_NUMBER"]
        or start["currency"] != "USD"
    ):
        raise ValueError("Wrong account")
    ref = str(UUID(start["id"]))
    pos = get("positions")
    orders = get("orders", status="open", limit=500, nested="true")
    through = datetime.now(UTC).isoformat()
    params = dict(direction="asc", page_size=100, until=through)
    seen = {}
    for _ in range(100):
        page = get("account/activities", **params)
        if not isinstance(page, list) or len(page) > 100:
            raise ValueError("Invalid page")
        for r in page:
            if not r["id"] or seen.get(r["id"], r) != r:
                raise ValueError("Conflicting activity")
            seen[r["id"]] = r
        if len(page) < 100:
            break
        token = page[-1]["id"]
        if token == params.get("page_token"):
            raise ValueError("Activity pagination stalled")
        params["page_token"] = token
    else:
        raise ValueError("Incomplete activities")
    end = get("account")
    if any(start[k] != end[k] for k in ("id", "account_number", "currency", "cash", "equity")):
        raise ValueError("Account changed during observation")
    rows = list(seen.values())
    checks = compare(pos, rows, D(end["cash"]), D(end["equity"]))
    if D(end["equity"]) <= 0:
        raise ValueError("Positive account equity required")
    summary = dict(
        **checks,
        positionCount=len(pos),
        returnedActivityCount=len(rows),
        openOrders=len(orders),
        settledCashFieldPresent=end.get("settled_cash") is not None,
        largestPositionPct=str(100 * max((abs(D(p["market_value"])) for p in pos), default=D(0)) / D(end["equity"])),
    )
    payload = dict(
        adapter="SHARED_PAPER_PREFUNDING_OBSERVATION",
        state="UNRESOLVED",
        coverage="PARTIAL",
        unresolved=["SETTLED_BASELINE_AND_OWNER_ENROLLMENT_REQUIRED"],
        seenAt=through,
        nativeAccountRef=ref,
        summary=summary,
        activities=rows,
        positions=pos,
        cash=end["cash"],
        equity=end["equity"],
        settledCash=end.get("settled_cash"),
    )
    return payload


def main():
    inbox = Path.home() / ".local/share/alpharadar/alpaca-paper/funding/inbox"
    identities = set()
    for path in inbox.glob("alpaca-activity-*.json"):
        raw = path.read_bytes()
        if path.stem != "alpaca-activity-" + sha256(raw).hexdigest():
            raise ValueError("Private activity evidence digest mismatch")
        identities.add(json.loads(raw)["accountRef"])
    if len(identities) != 1:
        raise ValueError("Unambiguous prior account evidence required")
    result = subprocess.run(
        ["podman", "exec", "-i", "alpharadar-basic-observe-api", "python", "-", "observer-read"],
        input=Path(__file__).read_text(),
        text=True,
        capture_output=True,
        check=True,
    )
    payload = json.loads(result.stdout)
    if payload["nativeAccountRef"] not in identities:
        raise ValueError("Account evidence mismatch")
    proc = subprocess.run(
        ["podman", "exec", "-i", "alpharadar-paper-conformance-api", "python", "-c", STORE],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    print(json.dumps(dict(receipt=str(UUID(proc.stdout.strip())), **payload["summary"])))


if __name__ == "__main__":
    try:
        if sys.argv == ["-", "observer-read"]:
            print(json.dumps(observe()))
        else:
            main()
    except Exception as e:
        sys.exit("Observation failed: " + type(e).__name__)
