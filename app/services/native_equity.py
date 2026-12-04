"""AR-004. First-party equity minutes for a newly funded, dedicated Alpaca Paper account."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal as D
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.alert import Alert
from app.models.gate import TradingGate
from app.models.momentum_risk import MomentumRiskRead
from app.models.momentum_worker import MomentumRunPosition
from app.models.native_ledger import NativeMinute, NativeOpening
from app.models.risk import RiskSnapshot
from app.research import alt_mom as m
from app.research.decisions import digest
from app.services.momentum_risk import flows_and_inventory, money, position_marks
from app.services.paper_inventory import observe
from scripts.paper_funding_history import activities

POLICY = "DEDICATED_ALPACA_PAPER_LEDGER_V1"


def binding():
    n = settings.MOMENTUM_NATIVE_ACCOUNT_ID
    if (
        settings.ENVIRONMENT not in {"test", "paper"}
        or settings.TRADING_MODE != "PAPER"
        or not settings.INSTALLATION_ID.startswith("momentum-native-")
        or not n
        or str(UUID(n)) != n
        or UUID(n) == UUID(settings.MOMENTUM_EXCLUDED_ACCOUNT_ID)
    ):
        raise ValueError("DISTINCT_DEDICATED_PAPER_ACCOUNT_REQUIRED")
    return n


def clean_opening(a, obs, rows, orders, now):
    native = binding()
    if (
        obs["native"] != native
        or paper.check_identity(a, native) != native
        or paper.check_identity(obs["account"], native) != native
    ):
        raise ValueError("MOM_ACCOUNT_BINDING_CHANGED")
    created = paper.stamp(a["created_at"])
    if (
        not timedelta(0) <= now - created <= timedelta(days=1)
        or not now - timedelta(seconds=10) <= obs["start"] <= obs["end"] <= now
    ):
        raise ValueError("NEW_ACCOUNT_OR_FRESH_OBSERVATIONS_REQUIRED")
    if orders or obs["positions"] or obs["orders"] or len(rows) != 1:
        raise ValueError("PRISTINE_ACCOUNT_REQUIRED")
    f = rows[0]
    if (
        f["activity_type"] not in {"JNLC", "CSD"}
        or f["status"] != "executed"
        or f["currency"] != "USD"
        or not f["id"]
        or money(f["net_amount"]) != 25000
    ):
        raise ValueError("OPENING_FUNDING_NOT_RECONCILED")
    for account in (a, obs["account"]):
        if (
            account["status"] != "ACTIVE"
            or account["currency"] != "USD"
            or any(
                account.get(k) is not False
                for k in ("account_blocked", "trading_blocked", "trade_suspended_by_user")
            )
            or any(money(account[k]) != 25000 for k in ("cash", "equity", "portfolio_value"))
            or money(account["long_market_value"])
            or money(account["short_market_value"], True)
            or money(account["buying_power"]) < 25000
        ):
            raise ValueError("OPENING_ACCOUNT_MISMATCH")
    return dict(
        policy=POLICY,
        native=native,
        createdAt=created.isoformat(),
        observedAt=obs["end"].isoformat(),
        equity="25000",
        cash="25000",
        fundingActivity=f["id"],
        fundingDigest=digest(f),
    )


async def initialize(
    desk,
    *,
    sessions=async_session_factory,
    read=paper.read,
    observe_account=observe,
    clock=lambda: datetime.now(UTC),
):
    native = binding()
    scope = settings.gate_scope
    async with sessions() as db:
        acct = await db.get(Account, desk)
        if not acct or acct.scope != scope or acct.broker_account_ref != native:
            raise ValueError("DESK_ACCOUNT_BINDING_REQUIRED")
        paper.assert_binding(acct)
        if await db.get(NativeOpening, native):
            raise ValueError("BASELINE_ALREADY_EXISTS")
    a = await read("/account")
    paper.check_identity(a, native)
    orders = await read("/orders", dict(status="all", limit=500, nested="true"), shape=list)
    rows, _ = await activities(read, clock())
    obs = await observe_account(native)
    now = clock()
    body = clean_opening(a, obs, rows, orders, now)
    # History is a diagnostic only. A known contradictory virgin-account equity
    # is a reason to quarantine this account, never an HWM input or correction.
    h = await read(
        "/account/portfolio/history",
        dict(
            start=body["createdAt"],
            end=now.isoformat(),
            timeframe="1Min",
            intraday_reporting="market_hours",
        ),
    )
    if (
        not isinstance(h.get("equity"), list)
        or len(h["equity"]) != len(h.get("timestamp", []))
        or any(x is not None and money(x) != 25000 for x in h["equity"])
        or (h.get("base_value") is not None and money(h["base_value"]) != 25000)
    ):
        raise ValueError("CONFLICTING_OPENING_HISTORY")
    final = await read("/account")
    paper.check_identity(final, native)
    if final["cash"] != a["cash"] or final["equity"] != a["equity"]:
        raise ValueError("ACCOUNT_CHANGED")
    body["advisoryHistoryDigest"] = digest([str(x) for x in h["equity"]])
    async with sessions.begin() as db:
        acct = await db.get(Account, desk, with_for_update=True)
        gate = await db.scalar(
            select(TradingGate)
            .where(
                TradingGate.environment == settings.ENVIRONMENT,
                TradingGate.installation_id == settings.INSTALLATION_ID,
            )
            .with_for_update()
        )
        if (
            not acct
            or acct.scope != scope
            or acct.broker_account_ref != native
            or acct.disconnected_at
            or not gate
            or gate.gate_status not in {"CLOSED", "FROZEN"}
        ):
            raise ValueError("LOCKED_DEDICATED_INSTALLATION_REQUIRED")
        db.add(NativeOpening(native=native, scope=scope, desk=desk, body=body))
    return digest(body)


def expected_next(after):
    minute = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = minute.astimezone(m.ET).date()
    for d, close in sorted(m.schedule(day, day).items()):
        op = datetime.combine(d, time(9, 30), m.ET)
        if minute <= close:
            return max(op, minute)
    raise ValueError("EXCHANGE_CALENDAR_UNKNOWN")


def protection(lines, orders, runs, native, now):
    """Credit only the same two orders a scoped worker reconciled as a linked pair.

    Alpaca may return a filled bracket parent with nested legs, flat open legs,
    or a nested OCO. Any other representation stays blocked.
    """
    flat = {}

    def flatten(row):
        if row["id"] in flat:
            raise ValueError("DUPLICATE_NATIVE_ORDER")
        flat[row["id"]] = row
        for child in row.get("legs") or []:
            flatten(child)

    for order in orders:
        flatten(order)
    matched = set()
    blockers = []
    by_asset = {line["assetId"]: line for line in lines}
    seen = set()
    for run in runs:
        plan = run.terms["plan"]
        asset = plan["asset"]
        if asset in seen or plan["account"] != native or plan["groupMode"] != "NATIVE_BRACKET_V1":
            raise ValueError("MANAGED_OWNERSHIP_UNKNOWN")
        seen.add(asset)
        if run.state == "PLANNED" and not run.observation and asset not in by_asset:
            continue
        line = by_asset.get(asset)
        obs = run.observation or {}
        if line:
            line.update(
                classification="MANAGED_UNPROTECTED",
                riskUsd=line["marketValueUsd"],
                stopOrderId=None,
            )
        ids = obs.get("workingIds", [])
        if (
            not line
            or run.state != "PROTECTED"
            or len(set(ids)) != 2
            or not set(ids) <= flat.keys()
            or obs.get("protected") != money(line["quantity"])
            or obs.get("owned") != obs["protected"]
            or not timedelta(0) <= now - paper.stamp(obs["at"]) <= timedelta(seconds=60)
        ):
            blockers.append("MANAGED_PROTECTION_UNCONFIRMED")
            continue
        pair = {flat[i]["type"]: flat[i] for i in ids}
        if (
            set(pair) != {"limit", "stop"}
            or any(
                k["asset_id"] != asset
                or k["symbol"] != plan["symbol"]
                or k["side"] != "sell"
                or k["status"] != "new"
                or k["time_in_force"] != "gtc"
                or k.get("extended_hours") is not False
                or money(k["qty"]) != obs["owned"]
                or money(k["filled_qty"]) != 0
                for k in pair.values()
            )
            or money(pair["limit"]["limit_price"]) != money(plan["target"])
            or money(pair["stop"]["stop_price"]) != money(plan["stop"])
            or pair["stop"].get("limit_price") is not None
        ):
            blockers.append("MANAGED_PROTECTION_UNCONFIRMED")
            continue
        matched.update(ids)
        for row in orders:
            if (
                row["id"] in obs["nativeOrders"].values()
                and row.get("order_class") == "bracket"
                and row["side"] == "buy"
                and row["status"] == "filled"
                and {k["id"] for k in row.get("legs") or []} == set(ids)
            ):
                matched.add(row["id"])
        line.update(
            classification="MANAGED_PROTECTED",
            stopOrderId=pair["stop"]["id"],
            riskUsd=str(money(line["quantity"]) * (money(plan["limit"]) - money(plan["stop"]))),
        )
    if set(flat) != matched:
        blockers.append("WORKING_ORDERS_REQUIRE_RECONCILIATION")
    return sorted(set(blockers))


async def record(
    desk,
    *,
    sessions=async_session_factory,
    read=paper.read,
    clock=lambda: datetime.now(UTC),
    observe_account=observe,
    return_sample=False,
):
    native = binding()
    scope = settings.gate_scope
    async with sessions() as db:
        base = await db.get(NativeOpening, native)
        if not base or base.scope != scope or base.desk != desk:
            raise ValueError("VERIFIED_DEDICATED_BASELINE_REQUIRED")
        opening = base.body
    obs = await observe_account(native)
    rows, _ = await activities(read, obs["end"])
    flows, net, cash = flows_and_inventory(rows)
    if not any(
        f["id"] == opening["fundingActivity"] and digest(f) == opening["fundingDigest"]
        for f in rows
    ):
        raise ValueError("OPENING_ACTIVITY_CHANGED")
    a = obs["account"]
    paper.check_identity(a, native)
    if abs(cash - money(a["cash"], True)) > D(".005"):
        raise ValueError("CASH_ACTIVITY_MISMATCH")
    now = clock()
    minute = obs["end"].replace(second=0, microsecond=0)
    day = minute.astimezone(m.ET).date()
    if (
        not datetime.combine(day, time(9, 30), m.ET)
        <= minute
        <= m.schedule(day, day).get(day, minute - timedelta(days=1))
    ):
        raise ValueError("OUTSIDE_RISK_SESSION")
    if obs["native"] != native:
        raise ValueError("ACCOUNT_CHANGED")
    # A native bracket/linked group is credited only after independent worker
    # reconciliation. An unsupported group cannot establish lower portfolio risk.
    lines, gross, risk = position_marks(obs, net, {}, now)
    problems = []
    for p in obs["positions"]:
        q = await read("/stocks/" + p["symbol"] + "/quotes/latest", dict(feed="iex"), market=True)
        v = q["quote"]
        if (
            q.get("symbol") != p["symbol"]
            or not timedelta(0) <= clock() - paper.stamp(v["t"]) <= timedelta(seconds=10)
            or v.get("bx") != "V"
            or v.get("ax") != "V"
            or v.get("c") != ["R"]
            or min(money(v["bs"]), money(v["as"])) <= 0
            or not 0 < money(v["bp"]) <= money(p["current_price"]) <= money(v["ap"])
        ):
            problems.append("STALE_POSITION_PRICE")
    final = await read("/account")
    paper.check_identity(final, native)
    if any(final[k] != a[k] for k in ("equity", "cash", "buying_power")) or clock() - obs[
        "start"
    ] > timedelta(seconds=10):
        raise ValueError("STALE_ACCOUNT_SAMPLE")
    eq = money(a["equity"])
    flow = sum(flows.values(), D(0))
    from app.services.momentum_morning import order_identity

    async with sessions.begin() as db:
        base = await db.get(NativeOpening, native, with_for_update=True)
        acct = await db.get(Account, desk)
        if acct.scope != scope or acct.broker_account_ref != native or acct.disconnected_at:
            raise ValueError("ACCOUNT_CHANGED")
        paper.assert_binding(acct)
        runs = (
            await db.scalars(
                select(MomentumRunPosition).where(
                    MomentumRunPosition.scope == scope,
                    MomentumRunPosition.account_id == desk,
                    MomentumRunPosition.state.not_in(["CLOSED", "ENTRY_SKIPPED"]),
                )
            )
        ).all()
        problems.extend(protection(lines, obs["orders"], runs, native, now))
        risk = sum((money(line["riskUsd"]) for line in lines), D(0))
        for line in lines:
            if line["classification"].endswith("_UNPROTECTED"):
                await db.execute(
                    insert(Alert)
                    .values(
                        id=digest([POLICY, scope, desk, line["assetId"], line["classification"]]),
                        scope=scope,
                        severity="CRITICAL",
                        alert_type=line["classification"],
                        message=f"{line['symbol']}: no verified stop; full market value charged as risk.",  # noqa: E501
                    )
                    .on_conflict_do_nothing()
                )
        last = await db.scalar(
            select(NativeMinute)
            .where(NativeMinute.native == native)
            .order_by(NativeMinute.minute.desc())
            .limit(1)
        )
        old = last.body["marks"] if last else {}
        prev = last.minute if last else paper.stamp(opening["observedAt"])
        # A rerun in this minute adds a current mark but does not replace the immutable minute.
        latest = await db.scalar(
            select(RiskSnapshot)
            .where(
                RiskSnapshot.scope == scope,
                RiskSnapshot.funded_account_id == desk,
                RiskSnapshot.momentum_marks["sourcePolicy"].as_string() == POLICY,
            )
            .order_by(RiskSnapshot.as_of_utc.desc())
            .limit(1)
        )
        if latest:
            if latest.as_of_utc > obs["end"]:
                raise ValueError("OUT_OF_ORDER_RISK_SAMPLE")
            old = latest.momentum_marks
        ok = (
            (last and minute == last.minute)
            or minute == expected_next(prev)
            or not last
            and minute == prev.replace(second=0, microsecond=0)
        )
        if not ok or old.get("historyGap"):
            problems.append("FIRST_PARTY_MINUTE_MISSING")
        delta = flow - D(old.get("netExternalUsd", opening["equity"]))
        peak = max(eq, D(old.get("peakEquity", opening["equity"])) + delta)
        same = old.get("session") == str(day)
        baseline = (
            D(
                old["sessionStartEquity"]
                if same
                else old.get("lastObservedEquity", opening["equity"])
            )
            + delta
        )
        if min(peak, baseline, eq) <= 0:
            raise ValueError("LOSS_BASELINE_INVALID")
        daily = bool((same and old.get("dailyLossPaused")) or eq <= baseline * D(".98"))
        latched = bool(old.get("drawdownLatched") or eq <= peak * D(".92"))
        if daily:
            problems.append("DAILY_LOSS_PAUSE")
        if latched:
            problems.append("DRAWDOWN_REAUTHORIZATION_REQUIRED")
        if risk >= eq * D(".02"):
            problems.append("PORTFOLIO_RISK_BUDGET_EXHAUSTED")
        ref = digest(
            [
                native,
                obs["end"].isoformat(),
                str(eq),
                str(cash),
                str(flow),
                lines,
                order_identity(obs["orders"]),
                problems,
            ]
        )
        marks = dict(
            sourcePolicy=POLICY,
            sourceRef=ref,
            session=str(day),
            heldAssets=list(sorted(p["assetId"] for p in lines)),
            openStopRisk=str(risk),
            priorCloseEquity=str(a["last_equity"]),
            peakEquity=str(peak),
            startingEquity=opening["equity"],
            sessionStartEquity=str(baseline),
            netExternalUsd=str(flow),
            cashFlowAdjusted=True,
            drawdownLatched=latched,
            lastObservedEquity=str(eq),
            dailyLossPaused=daily,
            historyGap="FIRST_PARTY_MINUTE_MISSING" in problems,
            eligible=not problems,
            blockers=problems,
            orderDigest=digest(order_identity(obs["orders"])),
        )
        result = dict(
            observedAt=obs["end"].isoformat(),
            marks=marks,
            equityUsd=str(eq),
            cashUsd=str(cash),
            holdings=lines,
            buyingPowerUsd=str(a["buying_power"]),
            activityDigest=digest(sorted(digest({k: str(v) for k, v in r.items()}) for r in rows)),
        )
        await db.execute(
            insert(NativeMinute)
            .values(native=native, minute=minute, body=result)
            .on_conflict_do_nothing()
        )
        await db.execute(
            insert(MomentumRiskRead)
            .values(id=ref, scope=scope, account_id=desk, body=result)
            .on_conflict_do_nothing()
        )
        await db.execute(
            insert(RiskSnapshot)
            .values(
                id=ref,
                scope=scope,
                funded_account_id=desk,
                as_of_utc=obs["end"],
                equity_usd=eq,
                household_equity_usd=eq,
                risk_fraction=D(".005"),
                gross_exposure_usd=gross,
                momentum_marks=marks,
            )
            .on_conflict_do_nothing()
        )
    return (result, obs) if return_sample else result
