"""AR-001/002/004: one ranked opening per account/session, from broker GETs."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

from fastapi import HTTPException
from sqlalchemy import select

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import async_session_factory
from app.models.mandate import Mandate
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.ranked_opening import RankedOpening
from app.models.risk import Reservation, RiskSnapshot
from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import bracket_certification as cert
from app.services import ranked_opening as auth
from app.services.momentum_calendar import earnings_due
from app.services.ticket_service import locked_gate


async def sample(b):
    from app.services.momentum_risk import capture

    record, obs = await capture(b["desk"], return_sample=True)
    if not record["marks"]["eligible"]:
        raise ValueError(",".join(record["marks"]["blockers"]))
    return obs, await opening_quotes(b)


async def opening_quotes(b):
    quotes, _ = await opening_observations(b)
    return quotes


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


async def portfolio(db, g, obs, now):
    from app.services.paper_balance import capacity

    md = await db.scalar(
        select(Mandate).where(Mandate.scope == g.scope).order_by(Mandate.revision.desc()).limit(1)
    )
    if (
        not md
        or digest(md.desk_terms) != g.body["mandateDigest"]
        or md.revision != g.body["mandateRevision"]
    ):
        raise ValueError("MANDATE_CHANGED")
    risk = await db.scalar(
        select(RiskSnapshot)
        .where(RiskSnapshot.scope == g.scope, RiskSnapshot.funded_account_id == g.account_id)
        .order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc())
        .limit(1)
    )
    mark = risk.momentum_marks if risk else None
    if (
        not mark
        or not now - timedelta(seconds=60) <= risk.as_of_utc <= now
        or not mark["sourceRef"]
        or mark["cashFlowAdjusted"] is not True
    ):
        raise ValueError("CURRENT_RECONCILED_RISK_REQUIRED")
    execution = g.body.get("groupMode") == cert.EXECUTION
    if execution and (
        not mark.get("equityCertificationRef")
        or mark["equityCertificationRef"] != g.body["riskCertification"]
        or mark["equityCertificationRef"]
        != cert.reference(g.scope, g.account_id, obs["native"], now)
    ):
        raise ValueError("RISK_CERTIFICATION_CHANGED")
    if execution or settings.ENVIRONMENT == "paper" or "sourcePolicy" in mark:
        from app.services.momentum_risk import POLICY

        if settings.INSTALLATION_ID.startswith("momentum-native-"):
            from app.services.native_equity import POLICY, binding

            if binding() != g.body["account"]:
                raise ValueError("NATIVE_GRANT_ACCOUNT_CHANGED")

        if (
            mark.get("sourcePolicy") != POLICY
            or mark.get("eligible") is not True
            or mark.get("dailyLossPaused") is not False
            or mark.get("blockers") != []
            or mark.get("orderDigest") != digest(order_identity(obs["orders"]))
        ):
            raise ValueError("MOMENTUM_RISK_BLOCKED")
    if (
        (obs["orders"] and "sourcePolicy" not in mark)
        or obs["native"] != g.body["account"]
        or not now - timedelta(seconds=10) <= obs["start"] <= obs["end"] <= now
    ):
        raise ValueError("ACCOUNT_SAMPLE_UNAVAILABLE")
    if await db.scalar(
        select(Reservation.id)
        .where(
            Reservation.scope == g.scope,
            Reservation.account_id == g.account_id,
            Reservation.status == "ACTIVE",
        )
        .limit(1)
    ):
        raise ValueError("COMPETING_RESERVATION")
    equity = D(paper.amount(obs["account"]["equity"]))
    prev = D(paper.amount(obs["account"]["last_equity"]))
    sectors = {r["sector"]: D(0) for r in g.body["ranked"]}
    assets = set()
    gross = D(0)
    for p in obs["positions"]:
        if p["side"] != "long" or p["asset_id"] in assets:
            raise ValueError("POSITION_CONFLICT")
        sector = md.desk_terms["dayInstrumentTerms"][p["asset_id"]]["sector"]
        v = D(paper.amount(p["market_value"]))
        assets.add(p["asset_id"])
        gross += v
        sectors[sector] = sectors.get(sector, D(0)) + v
    if (
        risk.equity_usd != equity
        or risk.gross_exposure_usd != gross
        or set(mark["heldAssets"]) != assets
        or D(mark["priorCloseEquity"]) != prev
        or type(mark["drawdownLatched"]) is not bool
    ):
        raise ValueError("RISK_BOOK_MISMATCH")
    reserve = D(md.desk_terms["cashReserveUsd"])
    return (
        m.OpeningBook(
            startingEquity=mark["startingEquity"],
            equity=equity,
            priorCloseEquity=mark.get("sessionStartEquity", prev),
            peakEquity=max(equity, D(mark["peakEquity"])),
            drawdownLatched=mark["drawdownLatched"],
            availableSettledCash=max(D(0), capacity(obs["account"], reserve)),
            occupiedAssets=tuple(sorted(assets)),
            openStopRisk=mark["openStopRisk"],
            sectorExposure=sectors,
            sourceRef=digest([risk.id, mark, obs["end"].isoformat()]),
        ),
        reserve,
        digest([risk.id, mark]),
    )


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


def bounded(b, batch, quotes, book, now, *, charge_fees_to_risk=False):
    scan = m.scan(batch)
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
        out = m.allocate(
            batch,
            at,
            subset,
            adjusted,
            regime_confirmed=batch.spy[-1].close * 200 > sum(x.close for x in batch.spy[-200:]),
            quote_cutoff=now,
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


async def one(*, sessions=async_session_factory, read=sample, clock=lambda: datetime.now(UTC)):
    now = clock()
    local = now.astimezone(m.ET)
    if (local.hour, local.minute) != (9, 45):
        from sqlalchemy import update

        async with sessions.begin() as db:
            stmt = update(RankedOpening).where(
                RankedOpening.scope == settings.gate_scope,
                RankedOpening.state.in_(["DRAFT", "SIGNED", "PROCESSING"]),
                RankedOpening.session <= local.date()
                if (local.hour, local.minute) > (9, 45)
                else RankedOpening.session < local.date(),
            )
            await db.execute(stmt.values(state="MISSED_OPENING"))
        return False
    async with sessions.begin() as db:
        g = await db.scalar(
            select(RankedOpening)
            .where(
                RankedOpening.scope == settings.gate_scope,
                RankedOpening.session == local.date(),
                RankedOpening.state == "SIGNED",
                RankedOpening.revoked.is_(False),
            )
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not g:
            return False
        if not await auth.valid(db, g, now, entry=True):
            g.state = "BLOCKED"
            g.result = {"reason": "INVALID_AUTHORITY"}
            return True
        b = g.body
        gid = g.id
        g.state = "PROCESSING"
    try:
        async with asyncio.timeout(max(0, 60 - local.second - local.microsecond / 1e6)):
            batch = auth.archive(date.fromisoformat(b["sourceSession"]))
            obs, quotes = await read(b)
            async with sessions.begin() as db:
                if await locked_gate(db, b["scope"]) != "OPEN":
                    raise ValueError("TRADING_GATE_CLOSED")
                g = await db.get(RankedOpening, gid, with_for_update=True)
                now = clock()
                if g.state != "PROCESSING" or not await auth.valid(db, g, now, entry=True):
                    raise ValueError("AUTHORIZATION_CHANGED")
                book, reserve, risk_digest = await portfolio(db, g, obs, now)
                rows = bounded(b, batch, quotes, book, now)
                q = {x.assetId: x for x in quotes}
                for r in rows:
                    if not r["units"]:
                        continue
                    ident = digest([g.scope, g.account_id, auth.VERSION, r["signalId"]])
                    p = dict(
                        id=ident,
                        scope=g.scope,
                        account=b["account"],
                        desk=g.account_id,
                        asset=r["asset"],
                        symbol=r["symbol"],
                        units=r["units"],
                        limit=r["limit"],
                        stop=r["stop"],
                        target=r["target"],
                        tick=r["tick"],
                        feeBoundUsd=r["fee"],
                        quoteFeed="iex",
                        session15=datetime.fromisoformat(b["managementUntil"])
                        .astimezone(m.ET)
                        .date()
                        .isoformat(),
                        activation=b["activation"],
                        revision=b["revision"],
                        run=b["run"],
                        signal=r["signalId"],
                        rank=r["rank"],
                        authorizationId=g.id,
                        authorizationDigest=digest(b),
                        allocation=book.sourceRef,
                        entryAt=b["open"],
                        entryDeadline=min(
                            q[r["asset"]].validUntil,
                            datetime.fromisoformat(b["open"]) + timedelta(minutes=1),
                        ).isoformat(),
                        cancelAt=b["cancel"],
                        cashReserveUsd=str(reserve),
                        otherReservedUsd="0",
                        release=b["release"],
                        riskCertification=b.get("riskCertification"),
                        groupMode=b["groupMode"],
                        resizeSeconds=b["resizeSeconds"],
                        approvedFrom=b["open"],
                        expires=b["managementUntil"],
                        openingEquity=str(book.equity),
                        occupiedAssets=list(book.occupiedAssets),
                        openingOrderIds=sorted(o["id"] for o in obs["orders"]),
                        openingOrderDigest=digest(order_identity(obs["orders"])),
                        openingPositionRiskValues={
                            p["asset_id"]: str(p["market_value"]) for p in obs["positions"]
                        },
                    )
                    if await db.get(Position, ident):
                        raise ValueError("DUPLICATE_SIGNAL")
                    if b["groupMode"] == cert.EXECUTION:
                        r["planDigest"] = digest(p)
                    db.add(
                        Position(
                            id=ident,
                            scope=g.scope,
                            account_id=g.account_id,
                            terms={"plan": p, "grant": gid},
                            state="AUTHORIZED",
                        )
                    )
                g.result = dict(
                    decisions=rows, openingBook=book.model_dump(mode="json"), riskDigest=risk_digest
                )
                g.state = "ALLOCATED"
                await db.flush()
    except (TimeoutError, ValueError, TypeError, KeyError, ArithmeticError, HTTPException) as exc:
        async with sessions.begin() as db:
            g = await db.get(RankedOpening, gid, with_for_update=True)
            if g.state == "PROCESSING":
                g.state = "BLOCKED"
                g.result = dict(
                    reason=str(exc)[:96] if type(exc) is ValueError else type(exc).__name__
                )
    return True
