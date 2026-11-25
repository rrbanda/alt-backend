"""AR-002/004: one price-only Paper PATCH, reachable only via a committed local exception."""

import argparse
import asyncio
import json
from datetime import UTC, datetime, time

from sqlalchemy import text

from app.brokers import alpaca_paper as paper
from app.brokers.mechanical_reader import ReceiptReader
from app.config import settings
from app.database import async_session_factory as sessions
from app.research.alt_mom import ET, schedule
from app.services.pilot_incidents import witness
from app.services.spy_target_reprice import native_id, once


async def patch_target(client, oid, body):
    """An ACK is diagnostic only. The independent reads determine disposition."""
    if str(client.base_url).rstrip("/") != paper.PAPER + "/v2" or set(body) != {
        "limit_price",
        "client_order_id",
    }:
        raise ValueError("PRICE_ONLY_PAPER_REPLACE_REQUIRED")
    response = await client.patch("/orders/" + native_id(oid), json=body)
    status = response.status_code
    ack = None
    if 200 <= status < 300:
        row = response.json()
        if row.get("client_order_id") == body["client_order_id"]:
            ack = native_id(row["id"])
    return dict(httpStatus=status, ack=ack, state="ACK_ONLY" if ack else "RESPONSE_REQUIRES_LOOKUP")


async def tick(ref):
    native = settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    if (
        settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT != "paper"
        or settings.BOT_MODE != "PAPER"
        or not settings.MOMENTUM_VALIDATION_WORKER
        or not settings.MOMENTUM_STANDING_PAPER
        or settings.ALPACA_BASE_URL.rstrip("/") != paper.PAPER
        or not native.endswith("7e7f")
    ):
        raise ValueError("ISOLATED_PAPER_ONLY")
    now = lambda: datetime.now(UTC)
    local = now().astimezone(ET)
    close = schedule(local.date(), local.date()).get(local.date())
    if not close or not datetime.combine(local.date(), time(9, 30), ET) <= local < close:
        return "OUTSIDE_REGULAR_SESSION"

    async def observe(a):
        async with sessions() as db:
            w = await witness(db, a["scope"], a["desk"], native)
            from app.services.auto_ranked_pilot import resolved_alert
            from app.services.standing_grant import external_alert, reserved_alert

            spy = await resolved_alert(db, (a["smoke"], {"native": native}, w["observation"]))
            held = await reserved_alert(
                db,
                dict(
                    scope=a["scope"],
                    desk=a["desk"],
                    account=native,
                    historicalReservation=w["hold"],
                ),
            )
            external = await external_alert(db, a["scope"], a["desk"])
            if await db.scalar(
                text("""select exists(select from alerts where scope=:s
                and severity='CRITICAL' and acknowledged_at is null and not (
                 account_id is not distinct from :d and (
                  (id is not distinct from cast(:spy as text) and alert_type='SPY_SMOKE_HALTED') or
                  (id is not distinct from cast(:held as text) and alert_type='EXIT_PENDING') or
                  (id is not distinct from cast(:ext as text) and alert_type='EXTERNAL_UNPROTECTED'))))"""),
                dict(s=a["scope"], d=a["desk"], spy=spy, held=held, ext=external),
            ):
                raise ValueError("UNRESOLVED_CRITICAL_BEFORE_REPRICE")
        asset = await paper.read("/assets/SPY")
        if (
            asset["id"] != a["asset"]
            or asset["symbol"] != "SPY"
            or asset["status"] != "active"
            or asset["class"] != "us_equity"
            or asset["tradable"] is not True
        ):
            raise ValueError("SPY_ASSET_NOT_TRADABLE")
        q = await paper.read("/stocks/SPY/quotes/latest", dict(feed="iex"), market=True)
        if q["symbol"] != "SPY":
            raise ValueError("SPY_QUOTE_REQUIRED")
        return w, q["quote"], await paper.read("/clock")

    async def replace(oid, body):
        reader = ReceiptReader()
        try:
            # No retry handler. Preserve the irreversible claim for all HTTP
            # statuses, malformed acknowledgments and transport failures.
            result = await patch_target(reader.client, oid, body)
        finally:
            await reader.close()
        async with sessions.begin() as db:
            await db.execute(
                text("""insert into spy_reprice_responses(consent,body)
                values(:r,cast(:b as jsonb))"""),
                dict(r=ref, b=json.dumps(result)),
            )

    return await once(sessions, ref, native, settings.PAPER_EXECUTOR_IMAGE, observe, replace, now)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ref", required=True)
    print(asyncio.run(tick(p.parse_args().ref)))
