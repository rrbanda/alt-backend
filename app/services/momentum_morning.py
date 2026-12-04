"""AR-001/002/004: one ranked opening per account/session, from broker GETs."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from fastapi import HTTPException

from app.brokers import alpaca_paper as paper
from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import ranked_opening as auth
from app.services.momentum_calendar import earnings_due


async def opening_quotes(b):
    quotes, _ = await opening_observations(b)
    return quotes


from app.research import entry_timing as timing  # noqa: E402


async def opening_observations(b):
    clock = await paper.read("/clock")
    now = datetime.now(UTC)
    if (
        clock["is_open"] is not True
        or not 0 <= (now - paper.stamp(clock["timestamp"])).total_seconds() <= 5
    ):
        raise ValueError("SESSION_OR_COMMITMENTS_UNKNOWN")
    quotes = []
    skipped = {}
    for r in b["ranked"]:
        if not r["maxQty"]:
            continue
        try:
            if earnings_due(r["symbol"], now, entry=True):
                skipped[r["asset"]] = "EARNINGS_SOON"
                continue
        except ValueError:
            skipped[r["asset"]] = "EARNINGS_COVERAGE_UNKNOWN"
            continue
        try:
            data = await paper.read(
                f"/stocks/{r['symbol']}/quotes/latest", dict(feed="iex"), market=True
            )
            q = data["quote"]
            received = datetime.now(UTC)
            at = paper.stamp(q["t"])
            timing.check_open(b, received, paper.stamp(clock["timestamp"]), at)
            if (
                data["symbol"] != r["symbol"]
                or q.get("c") != ["R"]
                or q["ax"] != "V"
                or q["bx"] != "V"
                or min(D(paper.amount(q[k])) for k in ("bs", "as")) <= 0
                or not at <= received < at + timedelta(seconds=10)
            ):
                skipped[r["asset"]] = "STALE_OR_UNVERIFIED_QUOTE"
                continue
            quotes.append(
                m.OpeningQuote(
                    assetId=r["asset"],
                    asOf=at,
                    receivedAt=received,
                    validUntil=at + timedelta(seconds=10),
                    bid=paper.amount(q["bp"]),
                    ask=paper.amount(q["ap"]),
                    tick=r["tick"],
                    feeBound=r["fee"],
                    sector=r["sector"],
                    sourceRef=digest([r["asset"], q["t"], str(q["bp"]), str(q["ap"])]),
                )
            )
        except (HTTPException, ValueError, KeyError, TypeError):
            skipped[r["asset"]] = "QUOTE_SOURCE_UNAVAILABLE"
            continue
    return quotes, skipped


def order_identity(rows):
    return sorted(
        [
            [
                o["id"],
                o["asset_id"],
                o["status"],
                o["side"],
                o["type"],
                str(o["qty"]),
                str(o["filled_qty"]),
                str(o.get("stop_price")),
                o["time_in_force"],
                str(o.get("limit_price")),
                o.get("extended_hours"),
                order_identity(o.get("legs") or []),
            ]
            for o in rows
        ]
    )


def bounded(
    b, batch, quotes, book, now, *, charge_fees_to_risk=False, scan_fn=None, allocate_fn=None
):
    scan = (scan_fn or m.scan)(batch)
    if (
        scan["sourceDigest"] != b["source"]
        or scan["configDigest"] != b["config"]
        or [(r["signalId"], r["assetId"], r["ticker"]) for r in scan["ranked"]]
        != [(r["signalId"], r["asset"], r["symbol"]) for r in b["ranked"]]
    ):
        raise ValueError("RANKED_SNAPSHOT_CHANGED")
    caps = auth.Limits.model_validate(b["limits"])
    at = datetime.fromisoformat(b["open"])
    cash = book.availableSettledCash
    exposure = dict(book.sectorExposure)
    occupied = list(book.occupiedAssets)
    used = risk = D(0)
    rows = []
    for r in b["ranked"]:
        if r.get("termsSkip"):
            rows.append(r | dict(units=0, reason=r["termsSkip"]))
            continue
        sector = r["sector"]
        fee = D(r["fee"])
        adjusted = book.model_copy(
            update=dict(
                availableSettledCash=cash,
                openStopRisk=book.openStopRisk + risk,
                occupiedAssets=tuple(occupied),
                sectorExposure=exposure,
            )
        )
        subset = tuple(q for q in quotes if q.assetId == r["asset"])
        out = (allocate_fn or m.allocate)(
            batch,
            at,
            subset,
            adjusted,
            regime_confirmed=batch.spy[-1].close * 200 > sum(x.close for x in batch.spy[-200:]),
            quote_cutoff=now,
            entry_policy=b,
        )
        item = next(i for i in out["decisions"] if i["signalId"] == r["signalId"])
        qty = 0
        if (
            item["state"] == "MODELED_ENTRY_PLAN"
            and r["maxQty"]
            and len(occupied) < caps.maxPositions
        ):
            if (item["limitUsd"], item["stopUsd"], item["targetUsd"]) != (
                r["limit"],
                r["stop"],
                r["target"],
            ):
                raise ValueError("SIGNED_PRICES_CHANGED")
            lim = D(r["limit"])
            d = lim - D(r["stop"])
            qty = max(
                0,
                min(
                    r["maxQty"],
                    item["units"],
                    int((caps.totalUsd - used - fee) / lim),
                    int(
                        (
                            caps.totalRiskUsd
                            - book.openStopRisk
                            - risk
                            - (fee if charge_fees_to_risk else 0)
                        )
                        / d
                    ),
                    int((book.equity * caps.maxSectorFraction - exposure.get(sector, D(0))) / lim),
                ),
            )
            if charge_fees_to_risk:
                qty = max(
                    0,
                    min(
                        qty,
                        int((min(caps.maxOrderRiskUsd, book.equity * D(".005")) - fee) / d),
                        int((book.equity * D(".02") - book.openStopRisk - risk - fee) / d),
                    ),
                )
            if qty:
                cost = qty * lim + fee
                cash -= cost
                used += cost
                risk += qty * d + (fee if charge_fees_to_risk else 0)
                exposure[sector] = exposure.get(sector, D(0)) + qty * lim
                occupied.append(r["asset"])
        rows.append(
            r
            | dict(units=qty, reason="ALLOCATED" if qty else item.get("reason", "SIGNED_CAPACITY"))
        )
    return rows
