"""Read-only E2E container check. Run with the ranked image's Python on stdin."""

import asyncio
import hashlib
import json
import sys
from datetime import UTC, date, datetime, time
from pathlib import Path

from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory
from app.services import ranked_opening, standing_swing


async def check(day):
    async with async_session_factory() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        native = settings.MOMENTUM_VALIDATION_ACCOUNT_ID
        standing_swing.worker_binding(native)
        desk = (
            await db.execute(
                text("select desk from pilot_risk_epochs where native=:n and scope=:s"),
                {"n": native, "s": settings.gate_scope},
            )
        ).scalar_one()
        grant, _ = await standing_swing.authority(db, desk, native, datetime.now(UTC))
        batch = ranked_opening.archive(day)
        raw = standing_swing.m.scan(batch)
        # This is a lookup for a trading date, not a call to the opening worker.
        entry = date.fromisoformat(str(raw["entrySession"]))
        at = datetime.combine(entry, time(9, 45), standing_swing.m.ET)
        _, run, scan, _ = await standing_swing.sources(db, desk, at, free=True)
        stock_ids = [(v["signalId"], v["assetId"], v["ticker"]) for v in raw["ranked"]]
        if (
            scan.session != day
            or run.scan_id != scan.id
            or [(v["signalId"], v["instrumentId"], v["symbol"]) for v in scan.selections]
            != stock_ids
            or scan.result["matched"] != len(stock_ids)
            or any(scan.evidence[v[0]]["snapshotId"] != raw["sourceDigest"] for v in stock_ids)
        ):
            raise ValueError("SCAN_RECEIPT_CHANGED")
        path = Path(settings.ALT_MOM_SCAN_ARCHIVE) / (str(day) + ".json")
        return dict(
            session=str(day),
            scanId=scan.id,
            coverage=scan.result["coverage"],
            archiveSha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            entrySession=str(entry),
            ranked=[v[2] for v in stock_ids],
            ownerGrant=grant["id"],
            brokerWriteAttempted=False,
        )


if __name__ == "__main__":
    print(json.dumps(asyncio.run(check(date.fromisoformat(sys.argv[1])))))
