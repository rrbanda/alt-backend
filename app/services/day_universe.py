"""AR-001: one immutable, point-in-time universe per installation and session."""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json

from fastapi import HTTPException
from sqlalchemy import JSON, Date, DateTime, Integer, String, UniqueConstraint, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import mapped_column

from app.database import Base
from app.brokers import alpaca_paper as market

VERSION = "STRAT-003-ORB.iex-v2"
METHOD = "ALPACA_MOST_ACTIVE_VOLUME_TOP_100"
EXCHANGES = {"NYSE", "NASDAQ", "AMEX", "ARCA", "BATS", "NYSEAMERICAN", "NYSEARCA"}


class DayUniverse(Base):
    __tablename__ = "day_universes"
    __table_args__ = (UniqueConstraint("scope", "version", "day"),)
    id = mapped_column(String(64), primary_key=True)
    scope = mapped_column(String(256), nullable=False)
    version = mapped_column(String(64), nullable=False)
    day = mapped_column(Date, nullable=False)
    observed = mapped_column(DateTime(timezone=True), nullable=False)
    captured = mapped_column(DateTime(timezone=True), nullable=False)
    source_count = mapped_column(Integer, nullable=False)
    members = mapped_column(JSON, nullable=False)


def choose(active, assets):
    listing = {
        a["symbol"]: a
        for a in assets
        if a.get("class") == "us_equity"
        and a.get("status") == "active"
        and a.get("tradable") is True
        and a.get("exchange") in EXCHANGES
    }
    if not listing or not 0 < len(active) <= 100:
        raise ValueError("INVALID_UNIVERSE_SOURCE")
    rows = []
    seen = set()
    for r in active:
        sym = r["symbol"]
        v = r["volume"]
        if sym in seen or type(v) is not int or v <= 0:
            raise ValueError("INVALID_ACTIVITY_RANKING")
        seen.add(sym)
        if sym in listing and re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", sym):
            rows.append(dict(symbol=sym, assetId=listing[sym]["id"], volume=v))
    return sorted(rows, key=lambda r: (-r["volume"], r["symbol"]))


async def resolve(db, scope, day, at, replay, window):
    q = select(DayUniverse).where(
        DayUniverse.scope == scope, DayUniverse.day == day, DayUniverse.version == VERSION
    )
    u = await db.scalar(q)
    if u is None and not replay and window and window[0] <= at < window[1]:
        try:
            active = await market.read(
                "/screener/stocks/most-actives",
                dict(by="volume", top=100),
                market=True,
                version="v1beta1",
            )
            assets = await market.read(
                "/assets", dict(asset_class="us_equity", status="active"), shape=list
            )
            observed = market.stamp(active["last_updated"])
            captured = datetime.now(UTC)
            if not window[0] <= observed <= captured < window[1] or captured - observed > timedelta(
                minutes=20
            ):
                raise ValueError("STALE_ACTIVITY_RANKING")
            members = choose(active["most_actives"], assets)
        except (ValueError, KeyError, TypeError) as e:
            raise HTTPException(503, {"error": "DAY_UNIVERSE_SOURCE_INVALID"}) from e
        key = sha256(
            json.dumps(
                [
                    scope,
                    VERSION,
                    day.isoformat(),
                    observed.isoformat(),
                    captured.isoformat(),
                    members,
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        await db.execute(
            insert(DayUniverse)
            .values(
                id=key,
                scope=scope,
                version=VERSION,
                day=day,
                observed=observed,
                captured=captured,
                source_count=len(active["most_actives"]),
                members=members,
            )
            .on_conflict_do_nothing(index_elements=["scope", "version", "day"])
        )
        await db.commit()
        u = await db.scalar(q)
    if u is None or (replay and u.captured > at):
        raise HTTPException(409, {"error": "NO_POINT_IN_TIME_DAY_UNIVERSE"})
    return [r["symbol"] for r in u.members], dict(
        id=u.id,
        selection=METHOD,
        sourceCount=u.source_count,
        providerAt=u.observed,
        capturedAt=u.captured,
        session=day,
        assetIds={r["symbol"]: r["assetId"] for r in u.members},
    )
