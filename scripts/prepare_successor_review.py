"""Create only the non-executable next-session proposal after a verified close."""

import argparse
import asyncio
from datetime import datetime, UTC, timedelta, time
from decimal import Decimal as D

from sqlalchemy import text
from app.database import async_session_factory
from app.brokers import alpaca_paper as p
from app.services import mechanical_receipts as c, standing_grant as g, standing_probe as probe
from app.services.aapl_public_reserve import resolve
from app.services.mechanical_replay import pin_proposal
from app.research import alt_mom as m, entry_timing as timing


async def prepare(original):
    now = datetime.now(UTC)
    async with async_session_factory.begin() as db:
        await g.require_control_login(db)
        ctx = await c.context(db, original, "CLOSE")
        await c.verified(db, ctx, "CLOSE")
        await g.pinned(db, ctx["scope"], ctx["desk"], ctx["native"], lock=True)
        previous = p.stamp(ctx["opening"]).astimezone(m.ET).date()
        day = min(d for d in m.schedule(previous, previous + timedelta(days=10)) if d > previous)
        opening = datetime.combine(day, time(9, 30), m.ET)
        if now >= opening - timedelta(minutes=5):
            raise ValueError("ADVANCE_WINDOW_MISSED")
        if not await db.scalar(
            text("select 1 from mechanical_pairs_v2 where original=:i"), {"i": original}
        ):
            asset, bars, cal = await probe.reference_inputs(now, p.read, day=day)
            if asset["id"] != ctx["asset"] or bars[-1].session != previous:
                raise ValueError("REFERENCE_NOT_BOUND")
            meta = await resolve(ctx["native"], ctx["asset"], "AAPL", now)
            tick = D(meta["tickUsd"])
            prices = m.bracket_prices(bars[-1].close, m.atr(bars), tick)
            order = probe.bracket_terms(
                day,
                opening,
                {"entryTiming": timing.OPEN},
                asset,
                bars,
                cal,
                meta,
                tick,
                *prices,
                False,
            )
            await pin_proposal(
                db,
                {
                    "original": original,
                    "scope": ctx["scope"],
                    "desk": ctx["desk"],
                    "native": ctx["native"],
                    "order": order,
                },
            )
        result = await c.owner_review(db, original)
        return {
            "review": result["ref"],
            "session": result["terms"]["entryFrom"],
            "authorized": False,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original")
    print(asyncio.run(prepare(parser.parse_args().original)))
