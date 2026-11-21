"""Persist modeled session receipts atomically. Never write to the operational cash book."""

from datetime import date, datetime

from sqlalchemy.dialects.postgresql import insert

from app.config import settings
from app.models.momentum import MomentumSessionLedger as Ledger
from app.research import alt_mom
from app.research.decisions import digest


async def store(db, result, *, through: date | None = None):
    """Commit the prefix through a session, retaining the *full* study identity.

    After interruption, recompute from the same immutable input and call store again.
    The existing prefix must agree byte-for-byte by canonical receipt digest.
    """
    if (
        settings.ENVIRONMENT not in {"paper", "test"}
        or settings.TRADING_MODE != "PAPER"
        or not settings.INSTALLATION_ID
        or result["kind"] != "MODELED_PORTFOLIO_REPLAY"
        or result["strategyId"] != alt_mom.ID
        or result["status"] != "RESEARCH_ONLY"
    ):
        raise ValueError("MOMENTUM_RESEARCH_REQUIRED")
    by_day = {}
    for e in result["events"]:
        d = datetime.fromisoformat(e["at"]).astimezone(alt_mom.ET).date()
        by_day.setdefault(d, []).append(e)
    for row in result["equityCurve"]:
        d = date.fromisoformat(row["session"])
        if through is not None and d > through:
            continue
        events = by_day.get(d, [])
        source = result["inputDigest"]
        body = dict(
            kind=result["kind"],
            strategyId=alt_mom.ID,
            executionProfile=result["executionProfile"],
            session=row,
            events=events,
            plans=[
                result["plans"][e["signalId"]] for e in events if e["state"] == "MODELED_ENTRY_PLAN"
            ],
            inputDigest=source,
        )
        fingerprint = digest(body)
        key = (settings.gate_scope, source, d)
        await db.execute(
            insert(Ledger)
            .values(scope=key[0], study=source, session=d, digest=fingerprint, receipt=body)
            .on_conflict_do_nothing()
        )
        existing = await db.get(Ledger, key)
        if not existing or existing.digest != fingerprint:
            raise ValueError("MOMENTUM_REPLAY_CONFLICT")
