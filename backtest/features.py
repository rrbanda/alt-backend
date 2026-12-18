"""Point-in-time feature sources for backtest variants.

A feature source answers "what did we know about these symbols at ``known_at(d)``?"
for one trading day. Every source must be point-in-time: no value may depend on
information that became available after ``known_at(d)``.

Sources:

* ``PremarketFeatureSource``: premarket change % and premarket volume / ADV,
  reconstructed from cached Alpaca 5-minute premarket bars
  (``premarket/{year}.parquet``, written by ``download_premarket``). Only bars that
  *close* by the 09:25 ET universe freeze are used.
* ``AltAgiFeatureSource``: optional alt-agi intelligence (CatalystAssessment) fetched
  with ``GET /v1/intelligence?known_at=...``. History from before the service existed
  returns nothing, and that is treated as absent, not as a signal. Results are cached on disk per
  day so runs are reproducible offline. Records are re-checked client-side
  (``recorded_at``/``as_of`` <= known_at < ``valid_until``), so a server that ignores
  ``known_at`` cannot leak look-ahead.
* ``StaticFeatureSource``: in-memory features for tests.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
UNIVERSE_FREEZE_ET = time(9, 25)  # RULE_MANIFEST["universe_freeze_et"]
OR_FREEZE_ET = time(9, 35)

Features = dict[str, dict[str, Any]]  # symbol → {feature: value}


def et_datetime(d: date, t: time) -> datetime:
    return datetime(d.year, d.month, d.day, t.hour, t.minute, t.second, tzinfo=ET)


class FeatureSource(Protocol):
    """Point-in-time per-day features. ``features_for`` must only use data <= known_at(d)."""

    name: str

    def known_at(self, d: date) -> datetime: ...

    def features_for(self, d: date, symbols: Sequence[str]) -> Features: ...


class StaticFeatureSource:
    """Fixed features keyed by (date, symbol). Used by tests and ad-hoc studies."""

    def __init__(self, data: dict[date, Features], name: str = "static",
                 at: time = UNIVERSE_FREEZE_ET) -> None:
        self.name = name
        self._data = data
        self._at = at

    def known_at(self, d: date) -> datetime:
        return et_datetime(d, self._at)

    def features_for(self, d: date, symbols: Sequence[str]) -> Features:
        day = self._data.get(d, {})
        return {s: dict(day[s]) for s in symbols if s in day}


class CompositeFeatureSource:
    """Merge several sources; later sources do not overwrite earlier keys."""

    def __init__(self, sources: Iterable[FeatureSource]) -> None:
        self.sources = list(sources)
        self.name = "+".join(s.name for s in self.sources) or "none"

    def known_at(self, d: date) -> datetime:
        return max((s.known_at(d) for s in self.sources), default=et_datetime(d, OR_FREEZE_ET))

    def features_for(self, d: date, symbols: Sequence[str]) -> Features:
        out: Features = {}
        for src in self.sources:
            for sym, feats in src.features_for(d, symbols).items():
                row = out.setdefault(sym, {})
                for k, v in feats.items():
                    row.setdefault(k, v)
        return out


# ---------------------------------------------------------------------------
# Premarket (Alpaca historical 5-minute premarket bars)
# ---------------------------------------------------------------------------


def summarize_premarket_bars(
    bars: Sequence[dict[str, Any]], d: date, freeze: time = UNIVERSE_FREEZE_ET,
    bar_minutes: int = 5,
) -> dict[str, Any] | None:
    """Last premarket price and volume from bars that CLOSE by ``freeze`` on day d.

    A 5-minute bar stamped 09:20 covers 09:20:00-09:24:59, so it is the last bar
    known at a 09:25 freeze. The 09:25 bar is excluded. Returns None when there are no bars.
    """
    freeze_dt = et_datetime(d, freeze)
    kept = []
    for b in bars:
        ts = datetime.fromisoformat(str(b["t"]).replace("Z", "+00:00")).astimezone(ET)
        start_ok = ts.date() == d and ts.time() >= time(4, 0)
        if start_ok and ts.timestamp() + bar_minutes * 60 <= freeze_dt.timestamp():
            kept.append((ts, b))
    if not kept:
        return None
    kept.sort(key=lambda x: x[0])
    return {
        "pm_last": str(kept[-1][1]["c"]),
        "pm_volume": int(sum(int(b.get("v", 0) or 0) for _, b in kept)),
        "pm_bars": len(kept),
    }


class PremarketFeatureSource:
    """premarket_change_pct, premarket_volume_adv from cached premarket + prefilter data."""

    name = "premarket"

    def __init__(self, data_root: Path | None = None) -> None:
        from backtest.cache import DATA_ROOT  # noqa: PLC0415

        self.root = data_root or DATA_ROOT
        self._pm: dict[int, dict[tuple[str, str], dict[str, Any]]] = {}
        self._pf: dict[int, dict[tuple[str, str], dict[str, Any]]] = {}

    def known_at(self, d: date) -> datetime:
        return et_datetime(d, UNIVERSE_FREEZE_ET)

    def _load(self, kind: str, year: int) -> dict[tuple[str, str], dict[str, Any]]:
        cache = self._pm if kind == "premarket" else self._pf
        if year not in cache:
            from backtest.cache import read_parquet  # noqa: PLC0415

            path = self.root / kind / f"{year}.parquet"
            rows: dict[tuple[str, str], dict[str, Any]] = {}
            if path.exists():
                for rec in read_parquet(path).to_dict("records"):
                    rows[(str(rec["date"]), str(rec["symbol"]))] = rec
            cache[year] = rows
        return cache[year]

    def features_for(self, d: date, symbols: Sequence[str]) -> Features:
        pm = self._load("premarket", d.year)
        pf = self._load("prefilter", d.year)
        out: Features = {}
        key = d.isoformat()
        for sym in symbols:
            p = pf.get((key, sym))
            if p is None:
                continue
            prior_close = Decimal(str(p["prior_close"]))
            adv = Decimal(str(p["adv14"]))
            m = pm.get((key, sym))
            feats: dict[str, Any] = {"prior_close": prior_close, "adv14": adv}
            raw_pc = p.get("prior_close_raw")
            if raw_pc not in (None, "") and str(raw_pc) != "nan":
                feats["prior_close_raw"] = Decimal(str(raw_pc))
            if m is not None and prior_close > 0:
                last = Decimal(str(m["pm_last"]))
                feats["premarket_change_pct"] = (last - prior_close) / prior_close
                feats["premarket_volume"] = int(m["pm_volume"])
                feats["premarket_volume_adv"] = (
                    Decimal(int(m["pm_volume"])) / adv if adv > 0 else None
                )
            out[sym] = feats
        return out


# ---------------------------------------------------------------------------
# alt-agi intelligence (optional, point-in-time via known_at)
# ---------------------------------------------------------------------------


def _parse_ts(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=ZoneInfo("UTC"))


def point_in_time_records(items: Iterable[dict[str, Any]], known_at: datetime) -> list[dict]:  # type: ignore[type-arg]
    """Keep records visible at ``known_at``: recorded and as_of <= known_at < valid_until.

    ``recorded_at`` is server-assigned in alt-agi, so it is the trustworthy knowledge
    time. Records without it are dropped (fail closed).
    """
    kept = []
    for r in items:
        rec_at = _parse_ts(r.get("recorded_at"))
        as_of = _parse_ts(r.get("as_of"))
        valid_until = _parse_ts(r.get("valid_until"))
        if rec_at is None or rec_at > known_at:
            continue
        if as_of is not None and as_of > known_at:
            continue
        if valid_until is not None and valid_until <= known_at:
            continue
        kept.append(r)
    return kept


def catalyst_features(records: Iterable[dict[str, Any]]) -> Features:
    """Latest (by recorded_at) CatalystItem per symbol → catalyst_status / category."""
    best: dict[str, tuple[datetime, dict[str, Any]]] = {}
    for r in records:
        rec_at = _parse_ts(r.get("recorded_at")) or datetime.min.replace(tzinfo=ZoneInfo("UTC"))
        typed = r.get("typed_output") or {}
        for item in typed.get("catalysts") or []:
            sym = item.get("symbol")
            if not sym:
                continue
            if sym not in best or rec_at >= best[sym][0]:
                best[sym] = (rec_at, item)
    return {
        sym: {"catalyst_status": it.get("status"), "catalyst_category": it.get("category")}
        for sym, (_, it) in best.items()
    }


AGI_PAGE_LIMIT = 200  # alt-agi GET /v1/intelligence max page size
AGI_MAX_PAGES = 50


class AltAgiFeatureSource:
    """CatalystAssessment features from alt-agi at ``known_at`` (default 09:35 ET).

    ``available_from``: first date alt-agi produced intelligence. Earlier days return {}
    without any request (absent, not negative). Network errors also return {}.
    """

    name = "alt_agi"

    def __init__(
        self,
        base_url: str,
        token: str = "",
        strategy_id: str = "ALT-ORB-01",
        environment: str = "paper",
        available_from: date | None = None,
        at: time = OR_FREEZE_ET,
        cache_dir: Path | None = None,
        fetch: Any = None,  # injectable: (url, params, headers) -> dict
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.strategy_id = strategy_id
        self.environment = environment
        self.available_from = available_from
        self._at = at
        self.cache_dir = cache_dir
        self._fetch = fetch
        self.timeout = timeout
        self._mem: dict[date, list[dict[str, Any]]] = {}
        # Days whose fetch failed: reported separately so an outage is not mistaken for
        # "no catalyst" (which vetoes every candidate in require-status variants).
        self.unavailable_days: set[date] = set()

    def known_at(self, d: date) -> datetime:
        return et_datetime(d, self._at)

    def _http_get(self, url: str, params: dict[str, Any], headers: dict[str, str]) -> dict:  # type: ignore[type-arg]
        import httpx  # noqa: PLC0415

        r = httpx.get(url, params=params, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        return dict(r.json())

    def _records(self, d: date) -> list[dict[str, Any]]:
        if d in self._mem:
            return self._mem[d]
        cache_file = self.cache_dir / f"{d.isoformat()}.json" if self.cache_dir else None
        items: list[dict[str, Any]]
        if cache_file is not None and cache_file.exists():
            items = list(json.loads(cache_file.read_text()))
        else:
            known = self.known_at(d)
            params = {
                "known_at": known.isoformat(),
                "strategy_id": self.strategy_id,
                "environment": self.environment,
                "typed_output_type": "CatalystAssessment",
                "session_date": d.isoformat(),
                # Server-side "now" filters are meaningless for history: re-apply PIT locally.
                "exclude_expired": "false",
                "exclude_superseded": "false",
                "limit": AGI_PAGE_LIMIT,
            }
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            fetch = self._fetch or self._http_get
            try:
                items = self._fetch_all_pages(fetch, params, headers)
            except Exception as exc:  # noqa: BLE001 — alt-agi input fails open: day reported UNAVAILABLE
                logger.warning("alt_agi features %s UNAVAILABLE: %s — reported, not cached", d, exc)
                self.unavailable_days.add(d)
                self._mem[d] = []
                return []  # not cached on disk: a transient error must not freeze absence
            if cache_file is not None:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps(items, default=str))
        self._mem[d] = items
        return items

    def _fetch_all_pages(
        self, fetch: Any, params: dict[str, Any], headers: dict[str, str]
    ) -> list[dict[str, Any]]:
        """Follow offset pagination (alt-agi caps ``limit`` at 200). Truncation would drop
        records depending on server sort order, so exceeding AGI_MAX_PAGES raises."""
        items: list[dict[str, Any]] = []
        for page in range(AGI_MAX_PAGES):
            body = fetch(f"{self.base_url}/v1/intelligence",
                         {**params, "offset": page * AGI_PAGE_LIMIT}, headers)
            batch = list(body.get("items") or [])
            items.extend(batch)
            has_more = body.get("has_more")
            last_page = has_more is False or (has_more is None and len(batch) < AGI_PAGE_LIMIT)
            if not batch or last_page:
                return items
        raise RuntimeError(
            f"more than {AGI_MAX_PAGES * AGI_PAGE_LIMIT} records — refusing to truncate"
        )

    def features_for(self, d: date, symbols: Sequence[str]) -> Features:
        if not self.base_url or (self.available_from and d < self.available_from):
            return {}
        recs = point_in_time_records(self._records(d), self.known_at(d))
        feats = catalyst_features(recs)
        wanted = set(symbols)
        return {s: f for s, f in feats.items() if s in wanted}
