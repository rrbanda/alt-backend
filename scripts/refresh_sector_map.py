#!/usr/bin/env python3
"""Refresh the ORB symbol → sector reference map (app/research/data/orb_sector_map.json).

The full-universe RVOL selection caps names per sector (RULE_MANIFEST
max_names_per_sector). The premarket scan only knows sectors for the few names it
returns, so the selection needs a sector for every liquid US stock. Sectors change
rarely; a checked-in, dated snapshot is deterministic and auditable.

Source: TradingView's public screener — the SAME sector taxonomy the premarket scan
(alt-agi PremktScanResult) carries, so both sources bucket identically.

The universe is deliberately wider than the worker's eligibility floors
(price > $5, ADV >= 1M shares) so names drifting across the floors keep a sector.

Usage:
    python scripts/refresh_sector_map.py            # writes the map
    python scripts/refresh_sector_map.py --check    # exit 1 if the map is stale

Run monthly (or after a large IPO wave) and commit the result.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "app" / "research" / "data" / "orb_sector_map.json"
SCAN_URL = "https://scanner.tradingview.com/america/scan"
PAGE = 1000
MIN_PRICE = 2.0           # below the $5 worker floor on purpose (margin)
MIN_AVG_VOLUME_10D = 200_000  # below the 1M-share ADV floor on purpose (margin)
MAX_AGE_DAYS = 45
MIN_SYMBOLS = 1000        # sanity floor: a smaller result means the query broke


def _query(offset: int) -> dict:  # type: ignore[type-arg]
    body = {
        "columns": ["name", "sector", "exchange"],
        "filter": [
            {"left": "type", "operation": "equal", "right": "stock"},
            {"left": "is_primary", "operation": "equal", "right": True},
            {"left": "exchange", "operation": "in_range", "right": ["NASDAQ", "NYSE", "AMEX"]},
            {"left": "close", "operation": "egreater", "right": MIN_PRICE},
            {"left": "average_volume_10d_calc", "operation": "egreater",
             "right": MIN_AVG_VOLUME_10D},
        ],
        "range": [offset, offset + PAGE],
        "sort": {"sortBy": "name", "sortOrder": "asc"},
    }
    r = httpx.post(SCAN_URL, json=body, timeout=30.0,
                   headers={"User-Agent": "altoguarda-sector-map/1.0"})
    r.raise_for_status()
    return dict(r.json())


def fetch_sectors() -> dict[str, str]:
    out: dict[str, str] = {}
    offset, total = 0, None
    while total is None or offset < total:
        page = _query(offset)
        total = int(page.get("totalCount") or 0)
        rows = page.get("data") or []
        if not rows:
            break
        for row in rows:
            name, sector, _exchange = (row.get("d") or [None, None, None])[:3]
            sym = str(name or "").strip().upper()
            sec = str(sector or "").strip()
            if sym and sec and sec.lower() != "nan":
                out[sym] = sec
        offset += PAGE
    return dict(sorted(out.items()))


def load_meta(path: Path = OUT) -> dict:  # type: ignore[type-arg]
    return dict(json.loads(path.read_text())) if path.exists() else {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the map is missing/stale")
    args = ap.parse_args(argv)

    if args.check:
        meta = load_meta()
        as_of = meta.get("as_of")
        if not as_of:
            print(f"sector map missing: {OUT}", file=sys.stderr)
            return 1
        age = (date.today() - date.fromisoformat(as_of)).days
        print(f"sector map as_of={as_of} age={age}d symbols={len(meta.get('sectors', {}))}")
        return 1 if age > MAX_AGE_DAYS else 0

    sectors = fetch_sectors()
    if len(sectors) < MIN_SYMBOLS:
        print(f"refusing to write: only {len(sectors)} symbols (< {MIN_SYMBOLS})", file=sys.stderr)
        return 1
    doc = {
        "as_of": datetime.now(UTC).date().isoformat(),
        "source": "tradingview-screener sector (same taxonomy as the premarket scan)",
        "universe": (f"US primary-listed stocks NASDAQ/NYSE/AMEX, close >= {MIN_PRICE}, "
                     f"avg volume 10d >= {MIN_AVG_VOLUME_10D}"),
        "sectors": sectors,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(doc, indent=0, sort_keys=False) + "\n", encoding="utf-8")
    counts: dict[str, int] = {}
    for s in sectors.values():
        counts[s] = counts.get(s, 0) + 1
    print(f"wrote {OUT.relative_to(ROOT)}: {len(sectors)} symbols, {len(counts)} sectors")
    for s, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {n:5d}  {s}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
