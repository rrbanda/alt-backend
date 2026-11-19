"""
Assembles a content-addressed Dataset JSON for STRAT-002-SEC-EPS-YOY
from SEC EDGAR filings and Alpaca IEX daily prices.

Usage (async context required):
    from app.research.dataset_assembler import assemble_and_save
    path = await assemble_and_save(cik_tickers, start, end, archive_dir)
    print("Dataset digest:", path.stem)

The resulting file is stored as <sha256hex>.json in PEAD_RESEARCH_ARCHIVE.
No data is read back; the pipeline pre-registers before inspecting results.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path

import httpx

from app.research.sec_universe import fetch_universe_filings
from app.research.sec_study import Dataset, Prices
from app.research.sec_yoy import Export

log = logging.getLogger(__name__)

_EDGAR_HEADERS = {
    "User-Agent": "alt-backend research/0.1 (operator contact: operator@localhost)"
}


async def _fetch_alpaca_calendar(
    client: httpx.AsyncClient,
    base_url: str,
    api_key: str,
    api_secret: str,
    start: date,
    end: date,
) -> list[date]:
    """Returns sorted list of trading session dates from Alpaca."""
    r = await client.get(
        f"{base_url}/v2/calendar",
        params={"start": start.isoformat(), "end": end.isoformat()},
        headers={"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret},
    )
    r.raise_for_status()
    return sorted(date.fromisoformat(s["date"]) for s in r.json())


async def _fetch_alpaca_bars(
    client: httpx.AsyncClient,
    base_url: str,
    data_url: str,
    api_key: str,
    api_secret: str,
    symbol: str,
    start: date,
    end: date,
) -> dict[date, dict]:
    """Returns {session_date: {open, close}} daily bars for symbol from Alpaca IEX."""
    headers = {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret}
    bars: dict[date, dict] = {}
    page_token = None
    while True:
        params: dict = {
            "symbols": symbol,
            "timeframe": "1Day",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "feed": "iex",
            "limit": 1000,
        }
        if page_token:
            params["page_token"] = page_token
        r = await client.get(
            f"{data_url}/v2/stocks/bars",
            params=params,
            headers=headers,
        )
        r.raise_for_status()
        body = r.json()
        for bar in body.get("bars", {}).get(symbol, []):
            try:
                d = date.fromisoformat(bar["t"][:10])
                bars[d] = {"open": str(bar["o"]), "close": str(bar["c"])}
            except (KeyError, ValueError):
                continue
        page_token = body.get("next_page_token")
        if not page_token:
            break
    return bars


async def assemble_dataset(
    cik_tickers: dict[str, str],
    start: date,
    end: date,
    *,
    alpaca_key: str,
    alpaca_secret: str,
    alpaca_base_url: str = "https://paper-api.alpaca.markets",
    alpaca_data_url: str = "https://data.alpaca.markets",
    source_ref: str = "SEC_EDGAR_10Q",
    market_source_ref: str = "ALPACA:IEX:RAW_DAILY",
) -> Dataset:
    """
    Builds a Dataset for STRAT-002-SEC-EPS-YOY covering [start, end].
    Fetches from SEC EDGAR (free) and Alpaca IEX (paper credentials).
    """
    # Fetch window slightly wider to get enough bars after the last filing
    price_end = min(end + timedelta(days=40), date.today())

    log.info("Fetching 10-Q filings for %d issuers, %s → %s", len(cik_tickers), start, end)
    filings = await fetch_universe_filings(cik_tickers, start, end)
    if not filings:
        raise ValueError(f"No filings found for window {start}–{end}")

    async with httpx.AsyncClient(timeout=60.0) as client:
        log.info("Fetching Alpaca trading calendar %s → %s", start, price_end)
        calendar = await _fetch_alpaca_calendar(
            client, alpaca_base_url, alpaca_key, alpaca_secret, start, price_end
        )

        # Collect unique symbols needed: all filing symbols + SPY
        symbols = sorted({"SPY", *(f.symbol for f in filings)})
        log.info("Fetching Alpaca IEX daily bars for %d symbols", len(symbols))

        tapes: dict[str, dict[date, dict]] = {}
        # Fetch sequentially to respect rate limits
        for sym in symbols:
            await asyncio.sleep(0.1)
            tapes[sym] = await _fetch_alpaca_bars(
                client,
                alpaca_base_url,
                alpaca_data_url,
                alpaca_key,
                alpaca_secret,
                sym,
                start,
                price_end,
            )
            log.debug("  %s: %d sessions", sym, len(tapes[sym]))

    # Build price rows: for each (cik, session_date) in calendar
    prices: list[Prices] = []
    for filing in filings:
        sym_tape = tapes.get(filing.symbol, {})
        for d in calendar:
            stock = sym_tape.get(d)
            spy = tapes.get("SPY", {}).get(d)
            if stock and spy:
                try:
                    prices.append(
                        Prices(
                            cik=filing.cik,
                            session=d,
                            open=stock["open"],
                            close=stock["close"],
                            benchmarkOpen=spy["open"],
                            benchmarkClose=spy["close"],
                        )
                    )
                except Exception as exc:
                    log.debug("Invalid price row %s %s: %s", filing.symbol, d, exc)

    log.info(
        "Assembled: %d filings, %d sessions, %d price rows",
        len(filings),
        len(calendar),
        len(prices),
    )
    return Dataset(
        sourceRef=source_ref,
        marketSourceRef=market_source_ref,
        calendar=calendar,
        filings=filings,
        prices=prices,
    )


def save_dataset(dataset: Dataset, archive_dir: Path) -> tuple[str, Path]:
    """Content-addresses the dataset and writes it to archive_dir/<digest>.json."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    raw = dataset.model_dump_json().encode()
    digest = sha256(raw).hexdigest()
    out = archive_dir / f"{digest}.json"
    if not out.exists():
        out.write_bytes(raw)
        log.info("Saved dataset %s (%d bytes)", digest[:16], len(raw))
    else:
        log.info("Dataset %s already exists, skipping write", digest[:16])
    return digest, out


async def assemble_and_save(
    cik_tickers: dict[str, str],
    start: date,
    end: date,
    archive_dir: Path,
    **kwargs,
) -> tuple[str, Path]:
    """Convenience wrapper: assemble + save, return (digest, path)."""
    dataset = await assemble_dataset(cik_tickers, start, end, **kwargs)
    return save_dataset(dataset, archive_dir)
