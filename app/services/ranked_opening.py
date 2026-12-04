"""AR-001/002/004: owner-attested and server-signed ALT-MOM Paper opportunity set."""

from decimal import ROUND_FLOOR
from decimal import Decimal as D
from pathlib import Path

import rfc8785
from pydantic import Field

from app.config import settings
from app.research import alt_mom as m
from app.research.decisions import Frozen, digest
from app.services import ticket_service as ts
from app.services.momentum_archive import Archive
from app.services.session_scan import MOMENTUM as VERSION  # noqa: F401 — re-export for test compatibility

PROFILE = "ALT_MOM_RANKED_OPENING_PAPER_V1"
EXISTING_BRACKET = "ALT_MOM_EXISTING_ACCOUNT_BRACKET_V1"


class Limits(Frozen):
    maxOrderUsd: D = Field(gt=0, max_digits=18, decimal_places=2)
    maxOrderRiskUsd: D = Field(gt=0, max_digits=18, decimal_places=2)
    totalUsd: D = Field(gt=0, max_digits=18, decimal_places=2)
    totalRiskUsd: D = Field(gt=0, max_digits=18, decimal_places=2)
    maxPositions: int = Field(gt=0, le=5, strict=True)
    maxSectorFraction: D = Field(gt=0, le=D(".35"))
    maxShares: int = Field(gt=0, le=10000000, strict=True)


def paper_scope(scope):
    if (
        settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT not in {"test", "paper"}
        or scope != settings.gate_scope
    ):
        ts.deny("PAPER_SCOPE_REQUIRED", 403)


def archive(day, *, complete=False):
    if not settings.ALT_MOM_SCAN_ARCHIVE:
        ts.deny("MOM_ARCHIVE_UNAVAILABLE")
    try:
        with (Path(settings.ALT_MOM_SCAN_ARCHIVE) / (str(day) + ".json")).open("rb") as f:
            raw = f.read(128 * 1024 * 1024 + 1)
        if len(raw) > 128 * 1024 * 1024:
            raise ValueError()
        a = Archive.model_validate_json(raw)
        if (
            a.batch.session != day
            or (complete and not a.universeComplete)
            or (settings.ENVIRONMENT == "paper" and a.evidenceClass != "PROVIDER_ARCHIVE")
        ):
            raise ValueError()
        return a.batch
    except (OSError, ValueError):
        ts.deny("MOM_ARCHIVE_UNAVAILABLE")


def canonical(b):
    # Use the strategy's registered opening_profile as the signing namespace.
    # Bodies created before this field existed fall back to PROFILE (same value
    # for ALT-MOM-01), so existing canonical bytes are unchanged.
    return rfc8785.dumps([b.get("opening_profile", PROFILE), b])


def ranked_terms(scan, md, limits):
    ranked = []
    for i, r in enumerate(scan["ranked"]):
        asset = r["assetId"]
        meta = (md.desk_terms.get("dayInstrumentTerms") or {}).get(asset, {})
        if not all(meta.get(k) for k in ("sector", "sectorRef", "feeUsd", "feeRef", "tickUsd")):
            ts.deny("MOM_INSTRUMENT_TERMS_REQUIRED")
        close = D(r["measurements"]["close"])
        atr = D(r["measurements"]["atr14"])
        tick = D(meta["tickUsd"])
        fee = D(meta["feeUsd"])
        if not tick.is_finite() or tick <= 0 or not fee.is_finite() or fee < 0:
            ts.deny("INVALID_INSTRUMENT_TERMS")
        limit = (close * D("1.005") / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        try:
            lim, stop, target = m.planned_prices(close, atr, limit, limit, tick)
            qty = max(
                0,
                min(
                    limits.maxShares,
                    int((limits.maxOrderUsd - fee) / lim),
                    int(limits.maxOrderRiskUsd / (lim - stop)),
                ),
            )
        except ValueError:
            lim, stop, target, qty = limit, None, None, 0
        ranked.append(
            dict(
                rank=i + 1,
                signalId=r["signalId"],
                asset=asset,
                symbol=r["ticker"],
                limit=str(lim),
                stop=str(stop) if stop else None,
                target=str(target) if target else None,
                maxQty=qty,
                sector=meta["sector"],
                tick=str(tick),
                fee=str(fee),
            )
        )
    return ranked


def view(row):
    return dict(
        id=row.id,
        session=str(row.session),
        state=row.state,
        revoked=row.revoked,
        canonical=canonical(row.body).decode(),
        digest=digest(row.body),
        result=row.result,
    )
