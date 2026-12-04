"""AR-004: deterministic account-bound Paper risk observations, independent of order authority."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.alert import Alert
from app.models.momentum_risk import EquityDay, MomentumRiskRead
from app.models.risk import RiskSnapshot
from app.research import alt_mom as strategy
from app.research.decisions import digest
from app.services.paper_inventory import observe
from scripts.paper_funding_history import activities

POLICY = "ALT_MOM_EXTERNAL_HOLDING_RISK_V1"
MIN = timedelta(minutes=1)
FLOW = {"CSD", "CSW", "JNLC"}
OPERATING = {"FILL", "FEE", "FEE_REG", "FEE_TAF", "DIV", "INT"}


def money(x, signed=False):
    return D(paper.amount(x, signed=signed))


def minute_page(raw, op, end):
    """No forward filling, duplicate minutes, missing cash-flow rows or implicit zero equity."""
    stamps = list(range(int(op.timestamp()), int(end.timestamp()) + 1, 60))
    if (
        raw.get("timeframe") != "1Min"
        or raw.get("timestamp") != stamps
        or len(raw["equity"]) != len(stamps)
    ):
        raise ValueError("INCOMPLETE_REGULAR_MINUTES")
    eq = [money(v) for v in raw["equity"]]
    if any(v <= 0 for v in eq):
        raise ValueError("EQUITY_MINUTE_UNKNOWN")
    flows = raw.get("cashflow", {})
    if not isinstance(flows, dict):
        raise ValueError("UNKNOWN_CASHFLOW_HISTORY")
    by_min = [{} for _ in stamps]
    for kind, values in flows.items():
        if len(values) != len(stamps):
            raise ValueError("INCOMPLETE_CASHFLOW_MINUTES")
        for i, v in enumerate(values):
            n = money(v, True)
            if n and kind not in FLOW:
                raise ValueError("UNCLASSIFIED_PORTFOLIO_FLOW")
            if n:
                by_min[i][kind] = str(n)
    return dict(
        start=op.isoformat(),
        end=end.isoformat(),
        minutes=stamps,
        equity=[str(n) for n in eq],
        flows=by_min,
    )


def flows_and_inventory(rows):
    flows = {}
    net = {}
    cash = D(0)
    seen = {}
    for r in rows:
        ref = r["id"]
        if ref in seen:
            if seen[ref] != r:
                raise ValueError("CONFLICTING_ACTIVITY")
            continue
        seen[ref] = r
        kind = r["activity_type"]
        if kind not in FLOW | OPERATING:
            raise ValueError("ACTIVITY_CLASSIFICATION_UNKNOWN")
        if kind in FLOW:
            if r.get("status") != "executed" or r.get("currency") != "USD":
                raise ValueError("CASHFLOW_NOT_VERIFIED")
            amt = money(r["net_amount"], True)
            if not amt or kind == "CSD" and amt < 0 or kind == "CSW" and amt > 0:
                raise ValueError("CASHFLOW_SIGN_UNKNOWN")
            k = (r["date"], kind, 1 if amt > 0 else -1)
            flows[k] = flows.get(k, D(0)) + amt
        if kind == "FILL":
            if r["side"] not in {"buy", "sell"} or not r.get("order_id"):
                raise ValueError("FILL_SIDE_UNKNOWN")
            qty = money(r["qty"])
            if qty <= 0:
                raise ValueError("FILL_UNITS_UNKNOWN")
            net[r["symbol"]] = net.get(r["symbol"], D(0)) + qty * (1 if r["side"] == "buy" else -1)
            cash += qty * money(r["price"]) * (1 if r["side"] == "sell" else -1)
        else:
            if r.get("currency") != "USD" or r.get("status") != "executed":
                raise ValueError("UNVERIFIED_CASH_ACTIVITY")
            cash += money(r["net_amount"], True)
    return flows, {s: q for s, q in net.items() if q}, cash


def loss_marks(pages, flows, current):
    """Dollar-adjust reference equity for verified external flows; losses stay latched."""
    if not pages:
        raise ValueError("NO_MINUTE_HISTORY")
    seen = {}
    peak = start = None
    drawdown = False
    daily = False
    for day, page in pages:
        daily = False
        base = None
        for x, flow in zip(page["equity"], page["flows"], strict=True):
            e = money(x)
            f = sum((money(v, True) for v in flow.values()), D(0))
            for kind, v in flow.items():
                n = D(v)
                k = (day, kind, 1 if n > 0 else -1)
                seen[k] = seen.get(k, D(0)) + n
            if start is None:
                if f <= 0 or abs(f - e) > D(".005"):
                    raise ValueError("INCEPTION_EQUITY_NOT_RECONCILED")
                start = peak = e
            else:
                peak += f
            base = e if base is None else base + f
            if min(base, peak) <= 0:
                raise ValueError("CASHFLOW_BASELINE_INVALID")
            peak = max(peak, e)
            daily |= e <= base * D(".98")
            drawdown |= e <= peak * D(".92")
    if seen != flows:
        raise ValueError("ACTIVITY_HISTORY_FLOW_MISMATCH")
    peak = max(peak, current)
    return dict(
        startingEquity=str(start),
        sessionStartEquity=str(base),
        peakEquity=str(peak),
        netExternalUsd=str(sum(seen.values())),
        dailyLossPaused=daily or current <= base * D(".98"),
        drawdownLatched=drawdown or current <= peak * D(".92"),
        cashFlowAdjusted=True,
    )


async def external_oco_stops(obs, managed, read):
    """Read back owner-placed OCO protection. Never place, cancel or adopt an order."""
    stops = {}
    for p in obs["positions"]:
        asset, symbol = p["asset_id"], p["symbol"]
        group = [o for o in obs["orders"] if o["asset_id"] == asset]
        if asset in managed or len(group) != 1 or group[0].get("order_class") != "oco":
            continue
        from uuid import UUID

        o = group[0]
        native = str(UUID(o["id"]))
        verified = await read("/orders/" + native, dict(nested="true"))
        legs = o.get("legs") or []
        if verified != o or len(legs) != 1:
            continue
        stop = legs[0]
        if (
            o["type"] != "limit"
            or stop["type"] != "stop"
            or stop.get("limit_price") is not None
            or str(UUID(stop["id"])) == native
            or not 0
            < money(stop["stop_price"])
            < money(p["current_price"])
            < money(o["limit_price"])
            or any(
                k.get("symbol") != symbol
                or k.get("asset_id") != asset
                or k.get("side") != "sell"
                or k.get("status") != "new"
                or k.get("time_in_force") != "gtc"
                or k.get("extended_hours") is not False
                or money(k["qty"]) != money(p["qty"])
                or money(k["filled_qty"]) != 0
                for k in (o, stop)
            )
        ):
            continue
        flat = await read(
            "/orders", dict(status="open", symbols=symbol, limit=500, nested="false"), shape=list
        )
        if (
            len(flat) == 2
            and {k["id"] for k in flat} == {native, stop["id"]}
            and all(
                all(
                    k.get(f) == leg.get(f)
                    for f in (
                        "id",
                        "symbol",
                        "asset_id",
                        "side",
                        "status",
                        "type",
                        "time_in_force",
                        "extended_hours",
                        "qty",
                        "filled_qty",
                        "limit_price",
                        "stop_price",
                    )
                )
                for k in flat
                for leg in (o, stop)
                if k["id"] == leg["id"]
            )
        ):
            stops[asset] = stop
    return stops


def position_marks(obs, ledger, managed, now, *, external_stops=None):
    """Only standalone active GTC sell stops are credited here. Unknown group semantics
    can never lower a charge. A separately reconciled native OCO can be added later."""
    a = obs["account"]
    equity = money(a["equity"])
    if not now - timedelta(seconds=10) <= obs["start"] <= obs["end"] <= now or equity <= 0:
        raise ValueError("STALE_ACCOUNT_VALUATION")
    result = []
    symbols = {}
    gross = risk = D(0)
    assets = set()
    order_ids = set()
    for r in obs["positions"]:
        asset = r["asset_id"]
        symbol = r["symbol"]
        qty = money(r["qty"])
        px = money(r["current_price"])
        v = money(r["market_value"])
        if (
            not asset
            or not symbol
            or asset in assets
            or symbol in symbols
            or r["side"] != "long"
            or qty <= 0
            or px <= 0
            or v <= 0
            or abs(qty * px - v) > D(".005")
        ):
            raise ValueError("POSITION_VALUE_OR_IDENTITY_UNKNOWN")
        assets.add(asset)
        symbols[symbol] = qty
        orders = [o for o in obs["orders"] if o["asset_id"] == asset]
        protected = False
        if len(orders) == 1:
            o = orders[0]
            if (
                o.get("side") == "sell"
                and o.get("type") == "stop"
                and o.get("status") == "new"
                and o.get("time_in_force") == "gtc"
                and o.get("order_class") in {"simple", ""}
                and not o.get("legs")
                and o.get("symbol") == symbol
                and o.get("extended_hours") is False
                and o.get("id")
                and money(o["qty"]) == qty
                and money(o["filled_qty"]) == 0
                and 0 < money(o["stop_price"]) < px
            ):
                protected = True
                order_ids.add(o["id"])
        external_stop = (external_stops or {}).get(asset)
        if external_stop is not None:
            protected = True
        stop_leg = external_stop or (orders[0] if orders else {})
        verified_group_risk = None
        if not protected and asset in managed and orders:
            # Use only observed, strategy-owned working groups. Pending/partial
            # legs require the order worker's reconciliation before opening buys.
            known = managed[asset]
            covered = group_risk = D(0)
            for o in orders:
                children = o.get("legs") or []
                if len(children) != 1 or o["id"] not in known["groups"]:
                    break
                s = children[0]
                if (
                    o.get("order_class") != "oco"
                    or o.get("type") != "limit"
                    or s.get("type") != "stop"
                    or s.get("limit_price") is not None
                    or money(s["stop_price"]) != money(known["stop"])
                    or money(o["limit_price"]) != money(known["target"])
                    or any(
                        k.get("symbol") != symbol
                        or k.get("asset_id") != asset
                        or k.get("side") != "sell"
                        or k.get("status") != "new"
                        or k.get("time_in_force") != "gtc"
                        or money(k["filled_qty"]) != 0
                        or k.get("extended_hours") is not False
                        for k in (o, s)
                    )
                    or money(o["qty"]) != money(s["qty"])
                ):
                    break
                covered += money(o["qty"])
                group_risk += money(o["qty"]) * max(
                    D(0), money(known["limit"]) - money(known["stop"])
                )
            else:
                if covered == qty and known["qty"] == qty:
                    protected = True
                    verified_group_risk = group_risk
                    order_ids.update(o["id"] for o in orders)
        protected_risk = (
            verified_group_risk
            if verified_group_risk is not None
            else qty * (max(px, money(r["avg_entry_price"])) - money(stop_leg["stop_price"]))
            if protected
            else v
        )
        status = ("MANAGED" if asset in managed else "EXTERNAL") + (
            "_PROTECTED" if protected else "_UNPROTECTED"
        )
        attribution = {}
        if asset not in managed:
            cost = money(r["avg_entry_price"]) if r.get("avg_entry_price") is not None else None
            stop = money(stop_leg["stop_price"]) if protected else None
            attribution = dict(
                riskBasis="MAX_MARK_OR_COST_TO_VERIFIED_STOP" if protected else "FULL_MARKET_VALUE",
                unrealizedPnlUsd=str(qty * (px - cost)) if cost is not None else None,
                markToStopDownsideUsd=str(qty * (px - stop)) if protected else None,
                entryToStopPnlUsd=str(qty * (stop - cost)) if protected else None,
            )
        result.append(
            dict(
                assetId=asset,
                symbol=symbol,
                quantity=str(qty),
                marketValueUsd=str(v),
                riskUsd=str(protected_risk),
                **attribution,
                classification=status,
                stopOrderId=stop_leg["id"] if protected else None,
            )
        )
        gross += v
        risk += protected_risk
    if symbols != ledger:
        raise ValueError("ACCOUNT_OWNERSHIP_OR_COMMITMENTS_UNKNOWN")
    if abs(money(a["cash"], True) + gross - equity) > D(".005"):
        raise ValueError("ACCOUNT_EQUITY_NOT_RECONCILED")
    return result, gross, risk


async def capture(
    desk,
    *,
    sessions=async_session_factory,
    read=paper.read,
    clock=lambda: datetime.now(UTC),
    observe_account=observe,
    return_sample=False,
):
    """Immutable historical pages are reused; current-session minutes and current positions are reread."""  # noqa: E501
    from app.models.momentum_worker import MomentumRunPosition

    if (
        settings.INSTALLATION_ID.startswith("momentum-native-")
        or settings.MOMENTUM_NATIVE_ACCOUNT_ID
    ):
        from app.services.native_equity import record

        return await record(
            desk,
            sessions=sessions,
            read=read,
            clock=clock,
            observe_account=observe_account,
            return_sample=return_sample,
        )

    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"test", "paper"}:
        raise ValueError("PAPER_REQUIRED")
    scope = settings.gate_scope
    async with sessions() as db:
        acct = await db.get(Account, desk)
        if not acct or acct.scope != scope:
            raise ValueError("ACCOUNT_SCOPE_MISMATCH")
        paper.assert_binding(acct)
        native = acct.broker_account_ref
        from app.models.momentum_worker import MomentumWrite

        managed = {}
        for r in (
            await db.scalars(
                select(MomentumRunPosition).where(
                    MomentumRunPosition.scope == scope,
                    MomentumRunPosition.account_id == desk,
                    MomentumRunPosition.state.not_in(["CLOSED", "ENTRY_SKIPPED"]),
                )
            )
        ).all():
            plan = r.terms["plan"]
            o = r.observation or {}
            orders = o.get("nativeOrders", {})
            groups = (
                await db.scalars(
                    select(MomentumWrite.id).where(
                        MomentumWrite.position_id == r.id,
                        MomentumWrite.command["kind"].as_string() == "OCO",
                    )
                )
            ).all()
            managed[plan["asset"]] = dict(
                groups={orders[i] for i in groups if i in orders},
                limit=plan["limit"],
                stop=plan["stop"],
                target=plan["target"],
                qty=o.get("protected"),
            )
    account = await read("/account")
    paper.check_identity(account, native)
    when = clock()
    created = paper.stamp(account["created_at"])
    local = when.astimezone(strategy.ET)
    calendar = strategy.schedule(created.astimezone(strategy.ET).date(), local.date())
    pages = []
    problems = []
    marks = {}
    lines = []
    gross = risk = None
    try:
        for d, close in sorted(calendar.items()):
            op = datetime.combine(d, time(9, 30), strategy.ET)
            if op > when:
                break
            if created > op:
                raise ValueError("MIDSESSION_INCEPTION_REVIEW_REQUIRED")
            end = min(close, when.replace(second=0, microsecond=0) - MIN)
            if end < op:
                raise ValueError("NO_COMPLETED_EQUITY_MINUTE")
            async with sessions() as db:
                saved = await db.get(EquityDay, (scope, desk, d))
            if saved:
                if saved.body["account"] != native or digest(saved.body) != saved.digest:
                    raise ValueError("HISTORY_BINDING_CHANGED")
                page = saved.body["page"]
                if paper.stamp(page["end"]) != close:
                    raise ValueError("HISTORY_CLOSE_CHANGED")
            else:
                response = await read(
                    "/account/portfolio/history",
                    dict(
                        start=op.isoformat(),
                        end=end.isoformat(),
                        timeframe="1Min",
                        intraday_reporting="market_hours",
                        cashflow_types="ALL",
                    ),
                )
                page = minute_page(response, op, end)
                if end == close:
                    body = dict(account=native, page=page)
                    key = digest(body)
                    async with sessions.begin() as db:
                        await db.execute(
                            insert(EquityDay)
                            .values(scope=scope, account_id=desk, session=d, digest=key, body=body)
                            .on_conflict_do_nothing()
                        )
                        if (await db.get(EquityDay, (scope, desk, d))).digest != key:
                            raise ValueError("HISTORY_REVISION_CONFLICT")
            pages.append((str(d), page))
    except (HTTPException, ArithmeticError, ValueError, KeyError, TypeError) as e:
        problems.append(str(e) if type(e) is ValueError else "HISTORY_SOURCE_UNAVAILABLE")
    obs = await observe_account(native)
    try:
        rows, _ = await activities(read, obs["end"])
        flows, ledger, booked_cash = flows_and_inventory(rows)
        if obs["native"] != native:
            raise ValueError("BROKER_IDENTITY_CHANGED")
        stops = await external_oco_stops(obs, managed, read)
        lines, gross, risk = position_marks(obs, ledger, managed, clock(), external_stops=stops)
        if abs(booked_cash - money(obs["account"]["cash"], True)) > D(".005"):
            problems.append("ACTIVITY_CASH_TIEOUT_FAILED")
        verified_assets = {
            l["assetId"] for l in lines if l["classification"].endswith("_PROTECTED")  # noqa: E741
        }
        if any(o["asset_id"] not in verified_assets for o in obs["orders"]):
            problems.append("OUTSTANDING_COMMITMENTS_UNRECONCILED")
        for p in obs["positions"]:
            # A successful HTTP read timestamps the account sample, not the price.
            q = await read(
                "/stocks/" + p["symbol"] + "/quotes/latest", dict(feed="iex"), market=True
            )
            v = q["quote"]
            t = clock()
            if (
                q.get("symbol") != p["symbol"]
                or v.get("c") != ["R"]
                or v.get("ax") != "V"
                or v.get("bx") != "V"
                or min(money(v["as"]), money(v["bs"])) <= 0
                or not timedelta(0) <= t - paper.stamp(v["t"]) <= timedelta(seconds=10)
                or not 0 < money(v["bp"]) <= money(p["current_price"]) <= money(v["ap"])
            ):
                problems.append("POSITION_PRICE_UNCONFIRMED")
        final = await read("/account")
        paper.check_identity(final, native)
        if final.get("equity") != obs["account"].get("equity") or final.get("cash") != obs[
            "account"
        ].get("cash"):
            problems.append("ACCOUNT_CHANGED_DURING_RISK_READ")
        if clock() - obs["start"] > timedelta(seconds=10):
            problems.append("STALE_ACCOUNT_VALUATION")
        if risk >= money(obs["account"]["equity"]) * D(".02"):
            problems.append("PORTFOLIO_RISK_BUDGET_EXHAUSTED")
        if any(l["classification"] == "MANAGED_UNPROTECTED" for l in lines):  # noqa: E741
            problems.append("MANAGED_PROTECTION_UNCONFIRMED")
        from app.services.equity_candidate import reviewed_pages

        reviewed, ref = reviewed_pages(scope, desk, native, clock(), pages, rows)
        marks = loss_marks(reviewed, flows, money(obs["account"]["equity"]))
        if ref:
            marks["equityCertificationRef"] = ref
    except (HTTPException, ArithmeticError, ValueError, KeyError, TypeError) as e:
        problems.append(str(e) if type(e) is ValueError else "ACCOUNT_HISTORY_UNKNOWN")
    end = obs["end"]
    equity = money(obs["account"]["equity"])
    from app.services.momentum_morning import order_identity

    src = digest(
        [
            POLICY,
            scope,
            native,
            end.isoformat(),
            [(d, digest(p)) for d, p in pages],
            lines,
            problems,
            marks,
        ]
    )
    async with sessions.begin() as db:
        acct = await db.get(Account, desk, with_for_update=True)
        if acct.scope != scope or acct.broker_account_ref != native or acct.disconnected_at:
            raise ValueError("ACCOUNT_CHANGED")
        previous = await db.scalar(
            select(RiskSnapshot)
            .where(
                RiskSnapshot.scope == scope,
                RiskSnapshot.funded_account_id == desk,
                RiskSnapshot.momentum_marks["sourcePolicy"].as_string() == POLICY,
            )
            .order_by(RiskSnapshot.as_of_utc.desc())
            .limit(1)
        )
        if previous and previous.as_of_utc > end:
            raise ValueError("OUT_OF_ORDER_RISK_OBSERVATION")
        old = previous.momentum_marks if previous else {}
        day = max(
            (
                str(d)
                for d, c in calendar.items()
                if datetime.combine(d, time(9, 30), strategy.ET) <= when
            ),
            default=None,
        )
        if (
            not pages
            or pages[-1][0] != day
            or not timedelta(0) <= clock() - obs["end"] <= timedelta(seconds=10)
            or paper.stamp(pages[-1][1]["end"])
            < min(calendar[date.fromisoformat(day)], clock().replace(second=0, microsecond=0) - MIN)
        ):
            problems.append("MINUTE_HISTORY_NOT_CURRENT")
        if (
            marks.get("cashFlowAdjusted")
            and old.get("verifiedPeakUsd")
            and old.get("verifiedNetFlowUsd")
        ):
            carried = (
                D(old["verifiedPeakUsd"])
                + D(marks["netExternalUsd"])
                - D(old["verifiedNetFlowUsd"])
            )
            marks["peakEquity"] = str(max(D(marks["peakEquity"]), carried))
            marks["drawdownLatched"] |= equity <= D(marks["peakEquity"]) * D(".92")
        marks["verifiedPeakUsd"] = marks.get("peakEquity", old.get("verifiedPeakUsd"))
        marks["verifiedNetFlowUsd"] = marks.get("netExternalUsd", old.get("verifiedNetFlowUsd"))
        marks.update(
            drawdownLatched=bool(old.get("drawdownLatched") or marks.get("drawdownLatched")),
            dailyLossPaused=bool(
                (old.get("session") == day and old.get("dailyLossPaused"))
                or marks.get("dailyLossPaused")
            ),
        )
        if marks["drawdownLatched"]:
            problems.append("DRAWDOWN_REAUTHORIZATION_REQUIRED")
        if marks["dailyLossPaused"]:
            problems.append("DAILY_LOSS_PAUSE")
        marks.update(
            sourcePolicy=POLICY,
            sourceRef=src,
            session=day,
            orderDigest=digest(order_identity(obs["orders"])),
            heldAssets=[l["assetId"] for l in lines],  # noqa: E741
            openStopRisk=str(risk) if risk is not None else None,
            priorCloseEquity=obs["account"].get("last_equity"),
            eligible=not problems,
            cashFlowAdjusted=marks.get("cashFlowAdjusted", False),
            blockers=problems,
        )
        record = dict(
            policy=POLICY,
            observedAt=end.isoformat(),
            holdings=lines,
            marks=marks,
            equityUsd=str(equity),
            riskBudgetUsd=str(equity * D(".02")),
            minutes=sum(len(p["equity"]) for _, p in pages),
            latestMinutePage=pages[-1][1] if pages and day == local.date().isoformat() else None,
        )
        await db.execute(
            insert(MomentumRiskRead)
            .values(id=src, scope=scope, account_id=desk, body=record)
            .on_conflict_do_nothing()
        )
        if gross is not None:
            # Dedicated single-account strategy view. Do not publish spendable cash.
            await db.execute(
                insert(RiskSnapshot)
                .values(
                    id=src,
                    scope=scope,
                    funded_account_id=desk,
                    as_of_utc=end,
                    equity_usd=equity,
                    household_equity_usd=equity,
                    risk_fraction=D(".005"),
                    gross_exposure_usd=gross,
                    momentum_marks=marks,
                )
                .on_conflict_do_nothing()
            )
        for l in lines:  # noqa: E741
            if l["classification"].endswith("_UNPROTECTED"):
                alert_id = digest([POLICY, scope, desk, l["assetId"], l["classification"]])
                await db.execute(
                    insert(Alert)
                    .values(
                        id=alert_id,
                        scope=scope,
                        account_id=desk,
                        severity="CRITICAL",
                        alert_type=l["classification"],
                        message=f"{l['symbol']}: no verified stop; full current market value charged as risk.",  # noqa: E501
                    )
                    .on_conflict_do_nothing()
                )
    return (record, obs) if return_sample else record


async def monitor():
    import asyncio
    import logging

    from app.models.strategy import StrategyActivation

    while True:
        try:
            at = datetime.now(strategy.ET)
            cal = strategy.schedule(at.date(), at.date())
            if settings.INSTALLATION_ID.startswith("momentum-native-"):
                from app.models.native_ledger import NativeOpening
                from app.services.native_equity import binding, record

                if (
                    at.date() in cal
                    and datetime.combine(at.date(), time(9, 30), strategy.ET)
                    <= at
                    < cal[at.date()] + MIN
                ):
                    async with async_session_factory() as db:
                        baseline = await db.get(NativeOpening, binding())
                    if baseline:
                        await record(baseline.desk)
                await asyncio.sleep(max(0.1, 60 - datetime.now(UTC).second))
                continue
            # Inside the opening minute the admission path captures synchronously.
            if (
                at.date() in cal
                and time(9, 30) <= at.time().replace(tzinfo=None)
                and at <= cal[at.date()] + timedelta(minutes=1)
                and not (at.hour == 9 and at.minute in {44, 45})
            ):
                async with async_session_factory() as db:
                    desks = (
                        await db.scalars(
                            select(StrategyActivation.account_id).where(
                                StrategyActivation.scope == settings.gate_scope,
                                StrategyActivation.actor == settings.OWNER_SUBJECT,
                                StrategyActivation.mode == "PAPER",
                                StrategyActivation.active.is_(True),
                                StrategyActivation.version == "ALT-MOM-01.1.0.0",
                            )
                        )
                    ).all()
                for desk in desks:
                    await capture(desk)
        except Exception as e:
            logging.error("Momentum risk capture unavailable: %s", type(e).__name__)
        await asyncio.sleep(60)
