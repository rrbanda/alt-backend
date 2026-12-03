"""AR-001/002/004 BT3: read-only underwriting inputs, never order authority.

Source contract: deployment pins one HTTPS origin. GET
/v1/alpaca-paper/YYYY-MM-DD/{native UUID}/{asset UUID}.json on that origin.
The publisher is the trusted distributor of licensed GICS classifications and
Alpaca account-specific schedules (including any clearing/regulatory charges).
No broker credentials are sent. Consumers never follow evidence links.

One immutable record per UTC day and identity; publisher must withdraw it
(404/410) on a material change, not revise in place. Record dates cannot
overlap another day's. ``Record`` below is the exact wire schema. Evidence
hashes identify the upstream documents, not a hash of proposed desk terms.
Fee covers ALL commissions/fees for any whole-share long round trip entered
under the cap, including partial executions and all exits regardless of exit
proceeds. A fee schedule that cannot establish that maximum is not a record.
Expiry is a deadline to enter, not the end of the bound on subsequent exits.
"""

import asyncio
import hashlib
import json
import re
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, localcontext
from time import monotonic
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.brokers import alpaca_paper as paper
from app.config import settings

Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Money = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,19})(\.[0-9]{1,18})?$")]
Sector = Literal[
    "Communication Services",
    "Consumer Discretionary",
    "Consumer Staples",
    "Energy",
    "Financials",
    "Health Care",
    "Industrials",
    "Information Technology",
    "Materials",
    "Real Estate",
    "Utilities",
]


class CommonRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    native: str
    asset: str
    symbol: str
    securityType: Literal["US_LISTED_COMMON_STOCK"]
    effectiveAt: AwareDatetime
    validUntil: AwareDatetime
    sector: Sector
    sectorSource: Literal["GICS"]
    sectorAsOf: AwareDatetime
    sectorEvidenceSha256: Hash
    feeSource: Literal["ALPACA_ACCOUNT_FEE_SCHEDULE"]
    feeAsOf: AwareDatetime
    feeEvidenceSha256: Hash
    maxEntryNotionalUsd: Money
    priceTickUsd: Money | None = None
    tickEvidenceSha256: Hash | None = None
    tickAsOf: AwareDatetime | None = None


class Record(CommonRecord):
    schemaVersion: Literal["ALPACA_PAPER_UNDERWRITING_V1"]
    feeScope: Literal["ALL_CHARGES_WHOLE_SHARE_LONG_ROUND_TRIP"]
    maxRoundTripFeeUsd: Money
    tickSource: Literal["ALPACA_INSTRUMENT_PRICE_GRID"] | None = None


class FeeRate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    code: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,39}$")]
    side: Literal["BUY", "SELL", "BOTH"]
    basis: Literal["PRINCIPAL", "SHARES", "FLAT"]
    rate: Money
    minimumUsd: Money
    capUsd: Money | None
    roundUpUsd: Money


class RecordV2(CommonRecord):
    schemaVersion: Literal["ALPACA_PAPER_UNDERWRITING_V2"]
    feeScope: Literal["STRESS_RESERVE_ESTIMATE"]
    feeModel: Literal["STRESS_2X_SELL_V1"]
    feeRates: Annotated[tuple[FeeRate, ...], Field(min_length=4, max_length=64)]
    tickSource: Literal["ALPACA_COMPATIBLE_ORDER_GRID"]
    regulatoryTickUsd: Money | None = None
    regulatoryTickRef: Hash | None = None


class AaplProbeRecord(RecordV2):
    schemaVersion: Literal["ALPACA_PAPER_AAPL_MECHANICAL_V2"]  # type: ignore[assignment]
    symbol: Literal["AAPL"]
    sector: None = None  # type: ignore[assignment]
    sectorSource: None = None  # type: ignore[assignment]
    sectorAsOf: None = None  # type: ignore[assignment]
    sectorEvidenceSha256: None = None  # type: ignore[assignment]


def rate_checks(rates):
    codes = {r.code for r in rates}
    if (
        len(codes) != len(rates)
        or not {"SEC", "TAF", "CAT", "COMMISSION"} <= codes
        or any(
            Decimal(r.roundUpUsd) <= 0
            or r.capUsd is not None
            and Decimal(r.capUsd) < Decimal(r.minimumUsd)
            for r in rates
        )
    ):
        raise ValueError("FEE_SCHEDULE_INCOMPLETE_OR_INVALID")


def priced_terms(meta, entry, qty):
    """Worst fragmentation scenario for a MODEL, not an upper bound on actual fees."""
    if (
        meta.get("feeModel") != "STRESS_2X_SELL_V1"
        or meta.get("feeScope") != "STRESS_RESERVE_ESTIMATE"
        or type(qty) is not int
        or qty < 1
        or (
            meta.get("purpose") == "AAPL_MECHANICAL_ONLY"
            and (qty != 1 or meta.get("symbol") != "AAPL")
        )
        or not entry.is_finite()
        or entry <= 0
        or entry * qty > Decimal(meta["maxEntryNotionalUsd"])
    ):
        raise ValueError("VERIFIED_RATE_CARD_AND_BOUNDED_SIZE_REQUIRED")
    rates = tuple(FeeRate.model_validate(r) for r in meta["feeRates"])
    rate_checks(rates)
    with localcontext() as c:
        c.prec = 90
        per = {}
        for r in rates:
            total = Decimal(0)
            for side, price in (("BUY", entry), ("SELL", 2 * entry)):
                if r.side not in (side, "BOTH"):
                    continue
                raw = Decimal(r.rate) * (price if r.basis == "PRINCIPAL" else Decimal(1))
                x = max(raw, Decimal(r.minimumUsd))
                if r.capUsd is not None:
                    x = min(x, Decimal(r.capUsd))
                unit = Decimal(r.roundUpUsd)
                total += qty * unit * (x / unit).to_integral_value(rounding=ROUND_CEILING)
            per[r.code] = format(total, "f")
        return meta | dict(
            feeUsd=format(sum(map(Decimal, per.values())), "f"),
            feeReserveBasis=dict(
                model=meta["feeModel"],
                shares=qty,
                entryLimitUsd=format(entry, "f"),
                stressedSaleUsdPerShare=format(entry * 2, "f"),
                assumedSharesPerFill=1,
                chargeEstimatesUsd=per,
            ),
        )


@dataclass(frozen=True)
class Cached:
    record: Record | RecordV2
    sha: str
    day_end: datetime


# Only conditional GETs reuse the cached record. Never serve it on error.
_cache: dict[str, Cached] = {}
_MAX_BYTES = 8192


def _url(native: str, asset: str, now: datetime) -> str:
    origin = settings.MOMENTUM_UNDERWRITING_ORIGIN.rstrip("/")
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", origin):
        raise ValueError("UNDERWRITING_REFERENCE_ORIGIN_REQUIRED")
    return f"{origin}/v1/alpaca-paper/{now.date()}/{native}/{asset}.json"


async def _fetch(url: str, sha: str | None) -> bytes | None:
    headers = {"Accept-Encoding": "identity", "Cache-Control": "no-cache"}
    if sha:
        headers["If-None-Match"] = f'"{sha}"'
    try:
        trust = ssl.create_default_context(cafile=settings.MOMENTUM_UNDERWRITING_CA_FILE or None)
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(
                timeout=3, trust_env=False, follow_redirects=False, verify=trust
            ) as client,
            client.stream("GET", url, headers=headers) as res,
        ):
            if res.status_code == 304 and sha:
                return None
            if res.status_code in (404, 410):
                raise ValueError("UNDERWRITING_REFERENCE_MISSING")
            if (
                res.status_code != 200
                or res.headers.get("content-encoding", "identity") != "identity"
            ):
                raise ValueError("UNDERWRITING_REFERENCE_UNAVAILABLE")
            data = bytearray()
            async for chunk in res.aiter_raw():
                if len(data) + len(chunk) > _MAX_BYTES:
                    raise ValueError("UNDERWRITING_REFERENCE_TOO_LARGE")
                data.extend(chunk)
            return bytes(data)
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
        raise ValueError("UNDERWRITING_REFERENCE_UNAVAILABLE") from None


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate key")
    return row


def _record(data: bytes, *, mechanical: bool = False) -> Record | RecordV2:
    try:
        row = json.loads(data, object_pairs_hook=_unique)
        for field in (
            "effectiveAt",
            "validUntil",
            "feeAsOf",
            *(() if mechanical else ("sectorAsOf",)),
        ):
            if not isinstance(row[field], str) or "T" not in row[field]:
                raise ValueError("ISO timestamp required")
        if mechanical or row.get("schemaVersion") == "ALPACA_PAPER_UNDERWRITING_V2":
            r = AaplProbeRecord.model_validate(row) if mechanical else RecordV2.model_validate(row)
            rate_checks(r.feeRates)
            if (
                (r.regulatoryTickUsd is None) != (r.regulatoryTickRef is None)
                or not r.priceTickUsd
                or not r.tickAsOf
                or not r.tickEvidenceSha256
            ):
                raise ValueError("INCOMPLETE_PRICE_GRID")
            if r.regulatoryTickUsd is not None and (
                Decimal(r.regulatoryTickUsd) <= 0
                or Decimal(r.priceTickUsd) % Decimal(r.regulatoryTickUsd) != 0
            ):
                raise ValueError("INCOMPATIBLE_PRICE_GRID")
            return r
        return Record.model_validate(row)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("UNDERWRITING_REFERENCE_INVALID") from None


async def resolve(native: str, asset: str, symbol: str, now: datetime) -> dict[str, Any]:
    """Resolve one symbol outside DB locks. Caller owns the clock and rechecks expiry."""
    return await _resolve(native, asset, symbol, now, mechanical=False)


async def resolve_probe(native: str, asset: str, symbol: str, now: datetime) -> dict[str, Any]:
    if symbol != "AAPL":
        raise ValueError("MECHANICAL_AAPL_ONLY")
    return await _resolve(native, asset, symbol, now, mechanical=True)


async def _resolve(
    native: str, asset: str, symbol: str, now: datetime, *, mechanical: bool
) -> dict[str, Any]:
    start = monotonic()
    try:
        if str(UUID(native)) != native or str(UUID(asset)) != asset:
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise ValueError("UNDERWRITING_IDENTITY_INVALID") from None
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", symbol):
        raise ValueError("UNDERWRITING_SYMBOL_INVALID")
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("UNDERWRITING_CLOCK_INVALID")
    now = now.astimezone(UTC)
    store = settings.MOMENTUM_SWING_REFERENCE_STORE if not mechanical else ""
    url = "" if store else _url(native, asset, now)
    if mechanical:
        url = url.replace("/v1/alpaca-paper/", "/v1/aapl-probe/")
    try:
        account = await paper.read("/account")  # type: ignore[no-untyped-call]
        paper.check_identity(account, native)  # type: ignore[no-untyped-call]
        if account.get("status") != "ACTIVE" or any(
            account.get(k) is not False
            for k in ("trading_blocked", "account_blocked", "trade_suspended_by_user")
        ):
            raise ValueError("UNDERWRITING_ACCOUNT_NOT_ELIGIBLE")
        a = await paper.read(f"/assets/{asset}")  # type: ignore[no-untyped-call]
    except HTTPException as exc:
        detail = exc.detail
        raise ValueError(
            detail.get("error", "UNDERWRITING_NATIVE_UNAVAILABLE")
            if isinstance(detail, dict)
            else "UNDERWRITING_NATIVE_UNAVAILABLE"
        ) from None
    if a.get("id") != asset or a.get("symbol") != symbol:
        raise ValueError("UNDERWRITING_ASSET_MISMATCH")
    if (
        a.get("class") != "us_equity"
        or a.get("status") != "active"
        or a.get("tradable") is not True
        or a.get("exchange") not in ("NYSE", "NASDAQ", "ARCA", "AMEX", "BATS", "NYSEARCA")
    ):
        raise ValueError("UNDERWRITING_ASSET_NOT_ELIGIBLE")
    tick = str(a["price_increment"]) if a.get("price_increment") is not None else None
    if tick is not None and (
        not re.fullmatch(r"(0|[1-9][0-9]{0,19})(\.[0-9]{1,18})?", tick) or Decimal(tick) <= 0
    ):
        raise ValueError("UNDERWRITING_NATIVE_TICK_UNVERIFIED")
    # Hash only the native fields used in the decision. Don't retain balances or credentials.
    facts = [
        native,
        asset,
        symbol,
        "ACTIVE",
        False,
        False,
        False,
        a["class"],
        a["status"],
        a["tradable"],
        a["exchange"],
        tick,
    ]
    native_sha = hashlib.sha256(json.dumps(facts, separators=(",", ":")).encode()).hexdigest()
    # Keep a high-water mark per publisher/account/security across day boundaries.
    key = f"{store or settings.MOMENTUM_UNDERWRITING_ORIGIN}/{native}/{asset}"
    if mechanical:
        key += "/aapl-probe"
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = day + timedelta(days=1)
    prior = _cache.get(key)
    if prior and end < prior.day_end:
        raise ValueError("UNDERWRITING_REFERENCE_ROLLBACK")
    if prior and end != prior.day_end:
        prior = None
    if store:
        from pathlib import Path

        from app.services.reference_publisher import lookup

        try:
            code, body, _ = await asyncio.to_thread(
                lookup,
                Path(store),
                native,
                asset,
                now.date(),
                f'"{prior.sha}"' if prior else None,
                now,
            )
        except (OSError, KeyError, TypeError, ValueError):
            raise ValueError("SWING_REFERENCE_STORE_UNAVAILABLE") from None
        if code not in (200, 304):
            raise ValueError("SWING_REFERENCE_NOT_CURRENT")
        data = body if code == 200 else None
    else:
        data = await _fetch(url, prior.sha if prior else None)
    if data is None:
        if prior is None:
            raise ValueError("UNDERWRITING_REFERENCE_UNAVAILABLE")
        item = prior
    else:
        item = Cached(_record(data, mechanical=mechanical), hashlib.sha256(data).hexdigest(), end)
    r = item.record
    if (r.native, r.asset, r.symbol) != (native, asset, symbol):
        raise ValueError("UNDERWRITING_REFERENCE_IDENTITY_MISMATCH")
    # Many Alpaca equity responses omit price_increment. A verified price
    # grid for this instrument may supply it; a lot-size field may not.
    tick_ref = "sha256:" + native_sha
    if any(x is not None for x in (r.priceTickUsd, r.tickSource, r.tickEvidenceSha256, r.tickAsOf)):
        if (
            r.priceTickUsd is None
            or Decimal(r.priceTickUsd) <= 0
            or not r.tickSource
            or not r.tickEvidenceSha256
            or not r.tickAsOf
            or r.tickAsOf > r.effectiveAt
            or (
                tick is not None
                and (
                    Decimal(r.priceTickUsd) % Decimal(tick) != 0
                    if isinstance(r, RecordV2)
                    else Decimal(tick) != Decimal(r.priceTickUsd)
                )
            )
        ):
            raise ValueError("UNDERWRITING_TICK_EVIDENCE_CONFLICT")
        tick = r.priceTickUsd
        tick_ref = "sha256:" + r.tickEvidenceSha256
    if tick is None:
        raise ValueError("UNDERWRITING_NATIVE_TICK_UNVERIFIED")
    if Decimal(r.maxEntryNotionalUsd) < 5000:
        raise ValueError("UNDERWRITING_FEE_CAP_NOT_COVERED")
    if not (
        day <= r.effectiveAt <= now < r.validUntil <= end
        and r.feeAsOf <= r.effectiveAt
        and (mechanical or r.sectorAsOf <= r.effectiveAt)
    ):
        raise ValueError("UNDERWRITING_REFERENCE_NOT_CURRENT")
    valid = min(r.validUntil, now + timedelta(seconds=60))
    if now + timedelta(seconds=monotonic() - start) >= valid:
        raise ValueError("UNDERWRITING_OBSERVATION_EXPIRED")
    # Re-read after await: concurrent fetches must agree even on a cold cache.
    seen = _cache.get(key)
    if seen:
        if seen.day_end == end and seen.sha != item.sha:
            raise ValueError("UNDERWRITING_DAILY_RECORD_CONFLICT")
        if (
            end < seen.day_end
            or (not mechanical and r.sectorAsOf < seen.record.sectorAsOf)
            or r.feeAsOf < seen.record.feeAsOf
        ):
            raise ValueError("UNDERWRITING_REFERENCE_ROLLBACK")
    elif len(_cache) >= 16384:
        raise ValueError("UNDERWRITING_CACHE_CAPACITY")
    _cache[key] = item
    return dict(
        native=native,
        asset=asset,
        symbol=symbol,
        eligible=True,
        tradable=True,
        **(
            dict(purpose="AAPL_MECHANICAL_ONLY")
            if mechanical
            else dict(
                sector=r.sector,
                sectorRef="sha256:" + r.sectorEvidenceSha256,
                sectorAsOf=r.sectorAsOf.isoformat(),
            )
        ),
        **(
            dict(
                feeRates=[x.model_dump() for x in r.feeRates],
                feeScope=r.feeScope,
                feeModel=r.feeModel,
                regulatoryTickUsd=r.regulatoryTickUsd,
                regulatoryTickRef=r.regulatoryTickRef,
                gridBasis=r.tickSource,
            )
            if isinstance(r, RecordV2)
            else dict(feeUsd=r.maxRoundTripFeeUsd)
        ),
        feeRef="sha256:" + r.feeEvidenceSha256,
        maxEntryNotionalUsd="5000",
        tickUsd=tick,
        tickRef=tick_ref,
        nativeRef="sha256:" + native_sha,
        nativeObservedAt=now.isoformat(),
        validUntil=valid.astimezone(UTC).isoformat(),
        referenceUrl=url,
        referenceSha256=item.sha,
        referenceCheckedAt=now.isoformat(),
        effectiveAt=r.effectiveAt.astimezone(UTC).isoformat(),
        referenceValidUntil=r.validUntil.astimezone(UTC).isoformat(),
        feeAsOf=r.feeAsOf.astimezone(UTC).isoformat(),
    )
