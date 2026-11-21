"""AR-004: private fixed-paper-host GETs; emit field presence and blockers only."""

import asyncio
import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.services.funding_evidence import account_blockers


async def main():
    paper.configured()
    if settings.BOT_MODE != "DISABLED":
        raise ValueError("Read-only profile required")
    a = await paper.read("/account")
    ref = paper.check_identity(a, None)
    if a.get("currency") != "USD":
        raise ValueError("USD required")
    positions = await paper.read("/positions", shape=list)
    orders = await paper.read(
        "/orders", {"status": "open", "limit": 500, "nested": "true"}, shape=list
    )
    await paper.identity(ref)
    report = dict(
        observedAt=datetime.now(UTC).isoformat(),
        source="ALPACA_PAPER_GET",
        accountNumberMatched=True,
        reportedFields={
            k: a.get(k) is not None
            for k in (
                "cash",
                "equity",
                "buying_power",
                "non_marginable_buying_power",
                "settled_cash",
                "unsettled_cash",
                "cash_withdrawable",
            )
        },
        positionsRead=True,
        openOrdersRead=True,
        openOrderLimitReached=len(orders) >= 500,
        hasPositions=bool(positions),
        hasOpenOrders=bool(orders),
        reasons=account_blockers(a),
        settledCashUsd=None,
        issuance="BLOCKED",
    )
    blob = json.dumps(report, sort_keys=True, indent=2).encode()
    d = Path.home() / ".local/share/alpharadar/funding-observations"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = d / f"{sha256(blob).hexdigest()}.json"
    dest.write_bytes(blob)
    print(blob.decode(), dest)


if __name__ == "__main__":
    asyncio.run(main())
