"""Survivorship supplement for 2023-03..2026-12: tickers that stopped trading.

Alpaca's asset list omits most delisted tickers (alt-data F-0005), yet still serves their
historical bars by ticker. This module turns Alpaca corporate-action payloads (mergers and
renames) plus a curated list of failures (bankruptcies are not corporate actions) into
``Delisting`` records: the ticker and the last date its bars are valid.

The cutoff rule matches alt-data ``scripts/truncate_supplement.py``: bars dated after the
effective date are dropped, because the ticker may then belong to another issuer.

Pure: no network. The fetching lives in ``scripts/swing_data.py``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

# Corporate-action types whose old symbol stops trading, and the payload field naming it.
_SYMBOL_FIELD: dict[str, str] = {
    "cash_mergers": "acquiree_symbol",
    "stock_mergers": "acquiree_symbol",
    "stock_and_cash_mergers": "acquiree_symbol",
    "name_changes": "old_symbol",
}
_DATE_FIELD: dict[str, str] = {
    "cash_mergers": "effective_date",
    "stock_mergers": "effective_date",
    "stock_and_cash_mergers": "effective_date",
    "name_changes": "process_date",
}

# Large-cap failures that are not corporate actions (no merger or rename record).
# Dates are the last regular-session trading day on the original listing.
CURATED_FAILURES: dict[str, date] = {
    "SIVB": date(2023, 3, 9),   # SVB Financial: halted 2023-03-10, FDIC receivership
    "SBNY": date(2023, 3, 10),  # Signature Bank: closed by regulators 2023-03-12
    "FRC": date(2023, 4, 28),   # First Republic: seized 2023-05-01, sold to JPM
}


@dataclass(frozen=True)
class Delisting:
    """A ticker whose bars are valid only up to and including ``last_date``."""

    symbol: str
    last_date: date
    kind: str
    successor: str | None = None


def parse_corporate_actions(payload: Mapping[str, Any]) -> list[Delisting]:
    """Delistings in one ``/v1/corporate-actions`` response body (``corporate_actions`` key)."""
    actions = payload.get("corporate_actions") or {}
    out: list[Delisting] = []
    for kind, field in _SYMBOL_FIELD.items():
        for row in actions.get(kind) or []:
            symbol = str(row.get(field) or "").strip().upper()
            raw_date = row.get(_DATE_FIELD[kind])
            if not symbol or not raw_date:
                continue
            successor = row.get("new_symbol") or row.get("acquirer_symbol")
            out.append(
                Delisting(
                    symbol=symbol,
                    last_date=date.fromisoformat(str(raw_date)[:10]),
                    kind=kind.rstrip("s"),
                    successor=str(successor).upper() if successor else None,
                )
            )
    return out


def merge(records: Iterable[Delisting]) -> dict[str, Delisting]:
    """One record per ticker; the earliest date wins.

    A ticker can appear more than once: renamed twice, or reused by a later issuer that was
    itself acquired. The earliest date is kept because bars after it may belong to someone
    else. Curated failures override corporate actions.
    """
    best: dict[str, Delisting] = {}
    for rec in records:
        cur = best.get(rec.symbol)
        if cur is None or rec.last_date < cur.last_date:
            best[rec.symbol] = rec
    for symbol, last in CURATED_FAILURES.items():
        best[symbol] = Delisting(symbol=symbol, last_date=last, kind="curated_failure")
    return dict(sorted(best.items()))


# Sentinel cutoff for tickers whose bars already end at the real delisting.
NO_CUTOFF = date(9999, 12, 31)


def from_reference(reference: Mapping[str, Any]) -> list[Delisting]:
    """Records from alt-data ``reference/delisted-supplement-2016-2023.yaml`` (the v3 list).

    Its ``corporate_actions`` maps ticker → effective date, and ``curated_effective_dates``
    dates some hand-checked names. The other curated names were checked on 2026-12-19: their
    bars end at the real delisting, so they get ``NO_CUTOFF``.
    """
    dated: dict[str, Any] = {
        **(reference.get("corporate_actions") or {}),
        **(reference.get("curated_effective_dates") or {}),
    }
    out = [
        Delisting(symbol=str(sym).upper(), last_date=date.fromisoformat(str(d)[:10]), kind="v3")
        for sym, d in dated.items()
        if d
    ]
    out += [
        Delisting(symbol=str(sym).upper(), last_date=NO_CUTOFF, kind="v3_curated")
        for sym in reference.get("curated") or []
        if str(sym) not in dated
    ]
    return out
