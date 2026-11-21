"""AR-004: test the inception-activity fallback with fixed Alpaca Paper GETs."""

import asyncio
import json
import os
import tempfile
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal as D
from decimal import localcontext
from hashlib import sha256
from pathlib import Path

from fastapi import HTTPException

from app.brokers import alpaca_paper as paper
from app.config import settings


async def activities(read, until):
    seen = {}
    tokens = set()
    params = dict(direction="asc", page_size=100, until=until.isoformat())
    for page in range(100):
        rows = await read("/account/activities", params, shape=list)
        if len(rows) > 100:
            raise ValueError("ACTIVITY_PAGE_INVALID")
        for r in rows:
            key = r.get("id")
            if not isinstance(key, str) or not key:
                raise ValueError("ACTIVITY_ID_MISSING")
            if key in seen and seen[key] != r:
                raise ValueError("ACTIVITY_CORRECTION_UNRECONCILED")
            seen[key] = r
        if len(rows) < 100:
            return list(seen.values()), page + 1
        token = rows[-1]["id"]
        if token in tokens:
            raise ValueError("REPEATED_ACTIVITY_PAGE")
        tokens.add(token)
        params = params | {"page_token": token}
    raise ValueError("ACTIVITY_PAGE_LIMIT")


def check(rows, cash):
    kinds = Counter()
    deposits = 0
    unknown = 0
    total = D(0)
    journals = []
    with localcontext() as ctx:
        ctx.prec = 80
        for r in rows:
            kind = r.get("activity_type")
            kinds[kind] += 1
            if kind == "FILL" and r.get("side") in {"buy", "sell"}:
                qty, price = [D(paper.amount(r.get(k))) for k in ("qty", "price")]
                if min(qty, price) <= 0:
                    raise ValueError("FILL_DATA_INVALID")
                total += qty * price * (1 if r["side"] == "sell" else -1)
            elif (
                kind in {"CSD", "CSW", "JNLC", "DIV", "FEE", "FEE_REG", "FEE_TAF", "INT"}
                and r.get("net_amount") is not None
            ):
                value = D(paper.amount(r["net_amount"], signed=True))
                deposits += int(kind == "CSD" and value > 0)
                if kind == "JNLC":
                    desc = str(r.get("description") or "").casefold()
                    journals.append(
                        dict(
                            positive=value > 0,
                            identifiesInitialFunding=any(
                                marker in desc
                                for marker in (
                                    "initial deposit",
                                    "initial funding",
                                    "initial balance",
                                    "initial cash",
                                )
                            ),
                            hasSettlementDate=bool(r.get("settlement_date")),
                        )
                    )
                total += value
            else:
                unknown += 1
    return dict(
        activityTypes=dict(kinds),
        distinctRecords=len(rows),
        positiveDepositRecords=deposits,
        unsupportedRecords=unknown,
        cashJournals=journals,
        cashMatchesMovementsFromZero=None if unknown else total == cash,
        # Matching arithmetic alone neither proves inception completeness nor settlement.
        fundedCapacityUsd=None,
    )


def save_evidence(bundle, inbox):
    """Preserve account evidence locally without exposing native records to logs."""
    raw = json.dumps(bundle, sort_keys=True, separators=(",", ":"), default=str).encode()
    h = sha256(raw).hexdigest()
    inbox.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=inbox, delete=False) as temp:
        name = Path(temp.name)
        try:
            temp.write(raw)
            temp.flush()
            os.fsync(temp.fileno())
            dest = inbox / f"alpaca-activity-{h}.json"
            try:
                os.link(name, dest)
            except FileExistsError:
                if sha256(dest.read_bytes()).hexdigest() != h:
                    raise ValueError("EVIDENCE_CONFLICT")
        finally:
            name.unlink(missing_ok=True)
    return h


async def main():
    paper.configured()
    if settings.BOT_MODE != "DISABLED":
        raise ValueError("Read-only profile required")
    a = await paper.read("/account")
    ref = paper.check_identity(a, None)
    if a.get("currency") != "USD":
        raise ValueError("Non-USD account")
    cutoff = datetime.now(UTC)
    rows, pages = await activities(paper.read, cutoff)
    end = await paper.read("/account")
    paper.check_identity(end, ref)
    cash = D(paper.amount(a.get("cash"), signed=True))
    summary = check(rows, cash)
    if D(paper.amount(end.get("cash"), signed=True)) != cash:
        summary["cashMatchesMovementsFromZero"] = None
        summary["readState"] = "CASH_CHANGED_DURING_READ"
    try:
        q = await paper.read("/stocks/SPY/quotes/latest", {"feed": "sip"}, market=True)
        age = (datetime.now(UTC) - paper.stamp(q["quote"]["t"])).total_seconds()
        sip = (
            "OBSERVED_WITHIN_TEN_SECONDS"
            if q.get("symbol") == "SPY" and 0 <= age <= 10
            else "RESPONSE_NOT_FRESH"
        )
    except HTTPException as e:
        sip = e.detail["error"]
    evidence = save_evidence(
        dict(
            kind="ALPACA_PAPER_ACTIVITY_EXPORT_V1",
            accountRef=ref,
            accountCreatedAt=a.get("created_at"),
            cutoff=cutoff.isoformat(),
            currency="USD",
            cashBefore=a["cash"],
            cashAfter=end["cash"],
            activities=rows,
            pages=pages,
            settledCashVerified=False,
        ),
        Path.home() / ".local/share/alpharadar/alpaca-paper/funding/inbox",
    )
    report = dict(
        observedAt=cutoff.isoformat(),
        accountBinding="MATCHED",
        pages=pages,
        activityEvidenceSha256=evidence,
        readThroughLastReturnedPage=True,
        latestSipProbe=sip,
        **summary,
    )
    raw = json.dumps(report, indent=2, sort_keys=True).encode()
    directory = Path.home() / ".local/share/alpharadar/funding-observations"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (sha256(raw).hexdigest() + ".json")
    path.write_bytes(raw)
    print(raw.decode(), path)


if __name__ == "__main__":
    asyncio.run(main())
