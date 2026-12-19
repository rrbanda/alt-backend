"""Live execution-cost calibration: entry slippage measured from paper fills.

L1 of the self-learning design (rrbanda/alt-data docs/self-learning-system.md): measure what
fills really cost, so backtest verdicts can stop assuming the 1-tick default. This module
only *measures* and writes an alt-data calibration record (status ``provisional``). Adopting
a record into the backtest cost model is a separate, reviewed decision, taken once a segment
has at least ``ADOPT_MIN_N`` fills.

Slippage = (actual_avg_entry - signal trigger_price) / trigger_price in bps (positive = paid
more than the trigger). R = the same price difference over the planned risk per share.
Segmented by worker config_digest (one rule set each): entry-mode changes alter what a fill
costs, so pooling across them would mislead.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

DB_ENV = "ALTOGUARDA_DRIFT_DATABASE_URL"   # the read-only DSN the drift monitor uses
ADOPT_MIN_N = 100

SQL_FILLS = """
SELECT s.session AS session, p.config_digest AS config_digest,
       p.actual_avg_entry AS fill, g.trigger_price AS trigger,
       p.planned_entry_price AS planned_entry, p.planned_stop_price AS planned_stop
  FROM orb_positions p
  JOIN orb_signals g ON g.id = p.signal_id
  JOIN orb_sessions s ON s.id = p.session_id
 WHERE p.actual_quantity > 0 AND p.actual_avg_entry > 0 AND g.trigger_price > 0
   AND s.session >= $1
 ORDER BY s.session
"""


@dataclass(frozen=True)
class Fill:
    session: date
    config_digest: str
    fill: Decimal
    trigger: Decimal
    planned_entry: Decimal
    planned_stop: Decimal

    @property
    def bps(self) -> float:
        return float((self.fill - self.trigger) / self.trigger * 10000)

    @property
    def r(self) -> float | None:
        risk = self.planned_entry - self.planned_stop
        return float((self.fill - self.trigger) / risk) if risk > 0 else None


def _stats(fills: list[Fill]) -> dict[str, Any]:
    bps = sorted(f.bps for f in fills)
    rs = [r for f in fills if (r := f.r) is not None]
    p90 = bps[min(len(bps) - 1, round(0.9 * (len(bps) - 1)))]
    return {"n": len(fills), "mean_bps": round(statistics.fmean(bps), 1),
            "median_bps": round(statistics.median(bps), 1), "p90_bps": round(p90, 1),
            "mean_R": round(statistics.fmean(rs), 3) if rs else None}


def summarize(fills: list[Fill], as_of: date) -> dict[str, Any] | None:
    """An alt-data calibration record (schemas/calibration.schema.json), or None if empty."""
    if not fills:
        return None
    by_digest: dict[str, list[Fill]] = {}
    for f in fills:
        by_digest.setdefault(f.config_digest, []).append(f)
    segments = [
        {"name": f"config_digest {dig[:8]}",
         "first_session": min(x.session for x in fs).isoformat(),
         "last_session": max(x.session for x in fs).isoformat(),
         **_stats(fs),
         "adoptable": len(fs) >= ADOPT_MIN_N}
        for dig, fs in sorted(by_digest.items(), key=lambda kv: min(x.session for x in kv[1]))
    ]
    return {
        "id": f"C-{as_of.isoformat()}-entry-slippage",
        "measures": "entry_slippage",
        "status": "provisional",
        "window": {"start": min(f.session for f in fills).isoformat(),
                   "end": max(f.session for f in fills).isoformat()},
        "sample": {"n": len(fills)},
        "values": {
            "definition": "(actual_avg_entry - signal trigger_price) / trigger_price, in bps;"
                          " positive = paid more than the trigger",
            "all": _stats(fills),
        },
        "segments": segments,
        "caveats": [
            f"Provisional: adopt a segment into the backtest cost model only by reviewed PR, and"
            f" only once it has n >= {ADOPT_MIN_N} fills (see 'adoptable').",
            "Segments are worker config digests: each is one rule set, and a change of entry"
            " mode changes what a fill costs.",
            "IEX-triggered: the trigger price is an IEX print, not the consolidated tape.",
        ],
        "source_query": "alt-backend backtest/calibration.py SQL_FILLS (read-only DSN "
                        f"{DB_ENV}), exported by backtest.cli calibration-export",
        "supersedes": None,
    }


async def _fetch(dsn: str, since: date) -> list[Fill]:
    import asyncpg  # noqa: PLC0415

    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://", 1),
                                 timeout=15, server_settings={
        "default_transaction_read_only": "on", "statement_timeout": "60000",
        "application_name": "alt-backtest-calibration"})
    try:
        async with conn.transaction(readonly=True):
            rows = await conn.fetch(SQL_FILLS, since)
    finally:
        await conn.close()
    return [Fill(r["session"], str(r["config_digest"]), Decimal(str(r["fill"])),
                 Decimal(str(r["trigger"])), Decimal(str(r["planned_entry"])),
                 Decimal(str(r["planned_stop"]))) for r in rows]


def load_fills(dsn: str, since: date) -> list[Fill]:
    import asyncio  # noqa: PLC0415

    return asyncio.run(_fetch(dsn, since))
