"""AR-004: independently approved, one-session mechanical commissioning only."""

import asyncio
import json
import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_FLOOR
from decimal import Decimal as D
from uuid import uuid4

from sqlalchemy import text

from app.brokers import alpaca_paper as p
from app.brokers import momentum_updates as ws
from app.config import settings
from app.research import alt_mom as m

TERM = "DATED_MECHANICAL_PREFLIGHT_V1"
DAY = date(2026, 11, 24)
START = datetime.combine(DAY, time(9, 25), m.ET)
OPEN = START + timedelta(minutes=5)
END = OPEN + timedelta(minutes=1)
BOOT = uuid4().hex


def terms(image):
    if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("DATED_RELEASE_PIN_REQUIRED")
    return dict(
        advancePolicy=TERM,
        releaseImage=image,
        session=str(DAY),
        preflightAt=START.isoformat(),
        entryFrom=OPEN.isoformat(),
        expires=END.isoformat(),
        renewal="NONE",
        afterExpiry="ATTRIBUTABLE_EXITS_ONLY",
    )


async def ready(db, ref, now):
    if (
        not OPEN <= now < END
        or not ws.updates.connected
        or ws.updates.native != settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    ):
        return False
    return bool(
        await db.scalar(
            text("""select exists(select 1 from dated_trial_checks r join dated_trial_checks c
        on c.grant_id=r.grant_id and c.phase='CLAIM' and c.outcome='STARTED' and c.boot=r.boot
        and c.stream_generation=r.stream_generation and c.observed_at between :start and r.observed_at
        where r.grant_id=:g and r.phase='RESULT' and r.outcome='GO' and r.boot=:b and r.stream_generation=:v
        and r.observed_at>=:start and r.observed_at<:end)"""),
            dict(
                g=ref,
                b=BOOT,
                v=ws.updates.generation,
                start=START,
                end=START + timedelta(minutes=1),
            ),
        )
    )


async def observe(db, row, now):
    from app.services import incident_journal
    from app.services import standing_grant as g
    from app.services import standing_probe as probe
    from app.services.aapl_public_reserve import resolve
    from app.services.instrument_underwriting import priced_terms
    from app.services.standing_worker_identity import verify
    from app.services.validation_book import account_sample, no_competing_reservations

    native = row["native"]
    desk = row["desk"]
    scope = row["scope"]
    await verify(db)
    await g.pinned(db, scope, desk, native)
    if (
        row["disabled_at"]
        or row["policy"]["releaseImage"] != settings.PAPER_EXECUTOR_IMAGE
        or incident_journal.records()
    ):
        raise ValueError("DATED_AUTHORITY_CHANGED")
    await no_competing_reservations(db, desk, native)
    if await db.scalar(
        text("""select exists(select 1 from standing_probes where native=:n
        union all select 1 from paper_validation_gates where native=:n
        union all select 1 from alerts where scope=:s and severity='CRITICAL' and alert_type<>'EXTERNAL_UNPROTECTED'
        and (acknowledged_at is null or created_at>=:issued))"""),
        dict(n=native, s=scope, issued=row["issued"]),
    ):
        raise ValueError("PROBE_OR_INCIDENT_EXISTS")
    if not ws.updates.connected or ws.updates.native != native:
        raise ValueError("STREAM_DISCONNECTED")
    clock = await p.read("/clock")
    stamp = p.stamp(clock["timestamp"])
    at = now()
    if (
        clock.get("is_open") is not False
        or p.stamp(clock["next_open"]) != OPEN
        or not timedelta(0) <= at - stamp <= timedelta(seconds=5)
    ):
        raise ValueError("PREOPEN_CLOCK_MISMATCH")
    cal = await p.read("/calendar", dict(start=str(DAY), end=str(DAY)), shape=list)
    if (
        len(cal) != 1
        or (cal[0]["date"], cal[0]["open"]) != (str(DAY), "09:30")
        or cal[0]["close"] != m.schedule(DAY, DAY)[DAY].astimezone(m.ET).strftime("%H:%M")
    ):
        raise ValueError("PREOPEN_CALENDAR_MISMATCH")
    asset, bars, _ = await probe.reference_inputs(at, p.read)
    meta = await resolve(native, asset["id"], "AAPL", now())
    tick = D(meta["tickUsd"])
    limit = (bars[-1].close * D("1.005") / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    risk = 2 * m.atr(bars)
    fees = D(priced_terms(meta, limit, 1)["feeUsd"])
    if (
        not D(".03") * limit <= risk <= D(".08") * limit
        or limit - risk < 1
        or limit > 5000
        or risk + fees > 125
    ):
        raise ValueError("REFERENCE_RISK_BLOCKED")
    reader = p.BookReader()
    try:
        book = await account_sample(native, read=reader)
    finally:
        reader.close()
    baseline = await db.scalar(
        text("select baseline from standing_sleeves where scope=:s and desk=:d and native=:n"),
        dict(s=scope, d=desk, n=native),
    )
    if (
        not book["reconciled"]
        or book["openOrderIds"]
        or D(book["availableCash"]) < 25000
        or not baseline
        or book["externalAssets"] != baseline["externalAssets"]
        or asset["id"] in book["externalAssets"]
        or p.stamp(meta["validUntil"]) <= now()
        or not timedelta(0) <= now() - book["at"] <= timedelta(seconds=5)
    ):
        raise ValueError("PREOPEN_BOOK_CHANGED")
    return dict(
        referenceSession=str(bars[-1].session),
        limit=str(limit),
        atr14=str(risk / 2),
        feeReserve=str(fees),
        bookAt=book["at"].isoformat(),
        asset=asset["id"],
        scope=scope,
        preopen=True,
    )


async def poll(sessions, *, now=lambda: datetime.now(UTC), check=observe):
    from app.services import standing_grant as g

    at = now()
    if not START <= at < START + timedelta(minutes=1):
        return
    async with sessions.begin() as db:
        row = (
            (
                await db.execute(
                    text(
                        """select * from standing_grants where term=:term and scope=:s and native=:n and disabled_at is null order by issued desc limit 1"""  # noqa: E501
                    ),
                    dict(
                        term=TERM, s=settings.gate_scope, n=settings.MOMENTUM_VALIDATION_ACCOUNT_ID
                    ),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            return
        row = await g.active(
            db, row["scope"], row["desk"], row["native"], at, for_entry=False, grant_id=row["id"]
        )
        gen = ws.updates.generation
        params = dict(g=row["id"], b=BOOT, v=gen, t=at)
        if not await db.scalar(
            text("""insert into dated_trial_checks(grant_id,phase,outcome,boot,stream_generation,observed_at,receipt)
            values(:g,'CLAIM','STARTED',:b,:v,:t,'{}') on conflict do nothing returning 1"""),
            params,
        ):
            return
    # A crash after CLAIM leaves no GO. No new process may retry or inherit a GO.
    try:
        async with asyncio.timeout(30), sessions() as db:
            evidence = await check(db, row, now)
        if (
            not ws.updates.connected
            or ws.updates.native != row["native"]
            or ws.updates.generation != gen
        ):
            raise ValueError("STREAM_CHANGED")
        state = "GO"
    except Exception as exc:
        state = "NO_GO"
        evidence = dict(
            reason=str(exc)
            if isinstance(exc, ValueError) and re.fullmatch("[A-Z_]{1,80}", str(exc))
            else type(exc).__name__
        )
    finished = now()
    if not at <= finished < START + timedelta(minutes=1):
        state = "NO_GO"
        evidence = dict(reason="MISSED_PREFLIGHT_DEADLINE")
    async with sessions.begin() as db:
        await db.execute(
            text("""insert into dated_trial_checks(grant_id,phase,outcome,boot,stream_generation,observed_at,receipt)
            values(:g,'RESULT',:result,:b,:v,:t,cast(:r as jsonb))"""),
            params | dict(t=finished, result=state, r=json.dumps(evidence)),
        )
