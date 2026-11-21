"""AR-004: GET-only reconciliation exhibit. No risk-source or release authority."""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

from sqlalchemy import select, text

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.gate import TradingGate
from app.models.momentum_risk import EquityDay
from app.research.alt_mom import ET, schedule
from app.research.decisions import digest
from app.services.day_account_source import observe
from app.services.momentum_risk import flows_and_inventory, position_marks
from scripts.paper_funding_history import activities, save_evidence


def reconstruct(at, rows, closes):
    """No same-minute lookahead. Date-only postings give intervals, not timestamps."""
    low = high = D(0)
    inventory = Counter()
    day = at.astimezone(ET).date().isoformat()
    for r in rows:
        if r["activity_type"] == "FILL":
            if paper.stamp(r["transaction_time"]) > at:
                continue
            sign = 1 if r["side"] == "buy" else -1
            qty = D(r["qty"]) * sign
            inventory[r["symbol"]] += qty
            low -= qty * D(r["price"])
            high -= qty * D(r["price"])
        elif r["date"] <= day:
            amount = D(r["net_amount"])
            low += amount if r["date"] < day else min(0, amount)
            high += amount if r["date"] < day else max(0, amount)
    shares = {s: q for s, q in inventory.items() if q}
    if any(q < 0 for q in shares.values()):
        raise ValueError("HISTORICAL_SHORT_OR_MISSING_ACTIVITY")
    marks = {s: closes.get((s, int(at.timestamp()) - 60)) for s in shares}
    value = None if None in marks.values() else sum(q * marks[s] for s, q in shares.items())
    return dict(
        cashBounds=[low, high],
        shares=shares,
        priorMinuteCloses=marks,
        equityBounds=None if value is None else [low + value, high + value],
    )


async def review(directory):
    if settings.BOT_MODE != "DISABLED" or settings.POSTFILL_PAPER_ENABLED:
        raise ValueError("READ_ONLY_DEPLOYMENT_REQUIRED")
    async with async_session_factory() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        gate = (
            await db.scalars(
                select(TradingGate).where(
                    TradingGate.environment == settings.ENVIRONMENT,
                    TradingGate.installation_id == settings.INSTALLATION_ID,
                )
            )
        ).one()
        if gate.gate_status != "FROZEN":
            raise ValueError("FROZEN_GATE_REQUIRED")
        acct = (
            await db.scalars(
                select(Account).where(
                    Account.scope == settings.gate_scope,
                    Account.broker_account_ref.is_not(None),
                    Account.disconnected_at.is_(None),
                )
            )
        ).one()
        paper.assert_binding(acct)
        ref = acct.broker_account_ref
        pages = (
            await db.scalars(
                select(EquityDay)
                .where(EquityDay.scope == acct.scope, EquityDay.account_id == acct.id)
                .order_by(EquityDay.session)
            )
        ).all()
    a = await paper.read("/account")
    paper.check_identity(a, ref)
    created = paper.stamp(a["created_at"])
    now = datetime.now(UTC)
    rows, _ = await activities(paper.read, now)
    flows, inventory, cash = flows_and_inventory(rows)
    symbols = sorted({r["symbol"] for r in rows if r["activity_type"] == "FILL"})
    args = dict(
        symbols=",".join(symbols), start=created.isoformat(), end=pages[-1].body["page"]["end"]
    )
    data = []
    closes = {}
    params = args | dict(feed="sip", adjustment="raw", timeframe="1Min", limit=10000)
    for _ in range(100):
        page = await paper.read("/stocks/bars", params, market=True)
        data.append(page)
        for s, bars in page["bars"].items():
            for b in bars:
                key = (s, int(paper.stamp(b["t"]).timestamp()))
                if key in closes or s not in symbols or not D(str(b["c"])) > 0:
                    raise ValueError("MARK_SOURCE_CONFLICT")
                closes[key] = D(str(b["c"]))
        if not page.get("next_page_token"):
            break
        params = params | dict(page_token=page["next_page_token"])
    else:
        raise ValueError("BAR_COVERAGE_UNKNOWN")
    actions = await paper.read(
        "/corporate-actions",
        dict(
            symbols=",".join(symbols),
            start=str(created.astimezone(ET).date()),
            end=str(now.astimezone(ET).date()),
            limit=1000,
        ),
        version="v1",
        market=True,
    )
    obs = await observe(ref)
    _, _, charge = position_marks(obs, inventory, {}, datetime.now(UTC))
    if D(obs["account"]["cash"]) != cash:
        raise ValueError("CURRENT_CASH_MISMATCH")
    tol = D(".005")
    comparisons = []
    counts = Counter()
    sessions = schedule(created.astimezone(ET).date(), now.astimezone(ET).date())
    expected = {d for d, t in sessions.items() if created < t <= now}
    for p in pages:
        if p.body["account"] != ref or p.digest != digest(p.body):
            raise ValueError("ARCHIVE_CHANGED")
        page = p.body["page"]
        day = p.session
        op = datetime.combine(day, datetime.min.time(), ET).replace(hour=9, minute=30)
        if day not in expected or page["minutes"] != list(
            range(int(op.timestamp()), int(sessions[day].timestamp()) + 1, 60)
        ):
            raise ValueError("ARCHIVE_MINUTES_INCOMPLETE")
        for ts, y in zip(page["minutes"], page["equity"], strict=True):
            mark = reconstruct(datetime.fromtimestamp(ts, UTC), rows, closes)
            interval = mark["equityBounds"]
            diff = None if interval is None else D(y) - min(max(D(y), interval[0]), interval[1])
            state = (
                "MISSING_MARK"
                if diff is None
                else "OUTSIDE_BOUNDS"
                if abs(diff) > tol
                else "WITHIN_BOUNDS"
            )
            counts[state] += 1
            comparisons.append(
                mark | dict(timestamp=ts, reported=y, differenceFromInterval=diff, state=state)
            )
    summary = dict(
        certified=False,
        method="Raw historical SIP previous completed minute close; no forward fill",
        toleranceUsd=str(tol),
        minutes=dict(counts),
        missingSessions=sorted(str(d) for d in expected - {p.session for p in pages}),
        first=comparisons[0],
        activityCount=len(rows),
        externalFlowUsd=str(sum(flows.values())),
        dateOnlyPostings=sum(r["activity_type"] != "FILL" for r in rows),
        cashUsd=str(cash),
        corporateActionCounts={k: len(v) for k, v in actions["corporate_actions"].items()},
        moreCorporateActions=bool(actions.get("next_page_token")),
        equityUsd=obs["account"]["equity"],
        exposureRiskUsd=str(charge),
        budgetUsd=str(D(obs["account"]["equity"]) * D(".02")),
        observedAt=obs["end"].isoformat(),
        workingOrders=len(obs["orders"]),
    )
    evidence = save_evidence(
        dict(
            summary=summary,
            sourceAccount=ref,
            activities=rows,
            bars=data,
            corporateActions=actions,
            brokerSample=obs,
            history=[p.body for p in pages],
            series=comparisons,
        ),
        directory,
    )
    print(json.dumps(summary | dict(evidenceSha256=evidence), default=str))


if __name__ == "__main__":
    import sys

    asyncio.run(review(Path(sys.argv[1])))
