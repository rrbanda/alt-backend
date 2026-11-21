"""AR-001/006: paired forward outcomes; a historical quote touch is not a broker fill."""

from collections import Counter
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select, text, update

from app.brokers import alpaca_paper as market
from app.config import settings
from app.database import async_session_factory
from app.models.strategy_agent import AgentRun, Evaluation
from app.research.day_breakout import windows
from app.services.account_service import require_account
from app.services.strategy_agent import VERSION
from app.research.decisions import digest

POLICY = "ORB-IEX-15M-V1"
HORIZON = timedelta(minutes=15)
GRACE = timedelta(seconds=10)
CENT = D(".01")
ET = ZoneInfo("America/New_York")


async def tape(symbol, start, end):
    rows = []
    tokens = set()
    params = dict(feed="iex", sort="asc", limit=10000, start=start.isoformat(), end=end.isoformat())
    for _ in range(5):
        result = await market.read(f"/stocks/{symbol}/quotes", params, market=True)
        if result.get("symbol") != symbol or not isinstance(result.get("quotes"), list):
            raise ValueError("INVALID_TAPE")
        rows.extend(result["quotes"])
        token = result.get("next_page_token")
        if not token:
            break
        if token in tokens:
            raise ValueError("INCOMPLETE_TAPE")
        tokens.add(token)
        params = params | {"page_token": token}
    else:
        raise ValueError("INCOMPLETE_TAPE")
    valid = []
    last = None
    for q in rows:
        t = market.stamp(q["t"])
        if not start <= t <= end or last and t < last:
            raise ValueError("INVALID_TAPE_ORDER")
        last = t
        if q.get("bx") != "V" or q.get("ax") != "V" or q.get("c") != ["R"]:
            continue
        bid, ask, bs, az = [D(market.amount(q[k])) for k in ("bp", "ap", "bs", "as")]
        if not 0 < bid <= ask or min(bs, az) <= 0:
            continue
        valid.append((t, bid, ask))
    return valid


def mark(after, expires, cap, entry, exit, start_exit, end_exit):
    eligible = [q for q in entry if after < q[0] < expires]
    if not eligible:
        return dict(state="ENTRY_QUOTES_UNAVAILABLE")
    fill = next((q for q in eligible if q[2] + CENT <= cap), None)
    if not fill:
        return dict(state="MISSED_LIMIT")
    result = dict(entryAt=fill[0].isoformat(), entryAsk=str(fill[2]), entryUsd=str(fill[2] + CENT))
    close = next((q for q in exit if start_exit <= q[0] < end_exit), None)
    if not close or close[1] <= CENT:
        return result | dict(state="EXIT_QUOTES_UNAVAILABLE")
    net = close[1] - CENT - (fill[2] + CENT) - 2 * CENT
    return result | dict(
        state="MODELED_CLOSED",
        exitAt=close[0].isoformat(),
        exitBid=str(close[1]),
        exitUsd=str(close[1] - CENT),
        roundTripFeesUsd="0.02",
        netPnlUsd=str(net),
    )


async def measure(e, run, now, read=tape):
    base = run.baseline
    start = datetime.fromisoformat(base["baselineDecisionAt"])
    horizon = start + HORIZON
    if now < horizon + GRACE:
        return None
    session = windows(start.astimezone(ET).date())
    i = next(
        i
        for i in base["items"]
        if i.get("signalId") and digest([run.id, i["signalId"]]) == e.signal
    )
    meta = dict(protocol=POLICY, horizonAt=horizon.isoformat(), measuredAt=now.isoformat())
    selected = e.status == "ACCEPTED" and e.finding["verdict"] == "SUPPORTED"
    reason = None
    if not session or horizon + GRACE > session[-1][1]:
        reason = "OUTSIDE_REGULAR_SESSION"
    elif start >= e.expires:
        reason = "MISSED_DECISION_WINDOW"
    if reason:
        return meta | dict(
            baseline=dict(state=reason), hermes=dict(state=reason if selected else "NOT_SELECTED")
        )
    try:
        entry = await read(i["symbol"], start, e.expires)
        exit = await read(i["symbol"], horizon, horizon + GRACE)
        cap = D(market.amount(i["evidence"]["ask"]))

        def arm(t):
            return mark(t, e.expires, cap, entry, exit, horizon, horizon + GRACE)

        return meta | dict(
            baseline=arm(start),
            hermes=dict(state="NOT_SELECTED")
            if not selected
            else dict(state="DECISION_TIME_UNKNOWN")
            if e.decided_at is None
            else dict(state="MISSED_DECISION_WINDOW")
            if not start <= e.decided_at < e.expires
            else arm(e.decided_at),
        )
    except (HTTPException, ValueError, KeyError, TypeError, ArithmeticError):
        return meta | dict(
            baseline=dict(state="QUOTE_EVIDENCE_UNAVAILABLE"),
            hermes=dict(state="QUOTE_EVIDENCE_UNAVAILABLE" if selected else "NOT_SELECTED"),
        )


async def settle_due(sessions=async_session_factory):
    now = datetime.now(UTC)
    async with sessions() as db:
        work = (
            await db.execute(
                select(Evaluation, AgentRun)
                .join(AgentRun, AgentRun.id == Evaluation.run)
                .where(
                    AgentRun.scope == settings.gate_scope,
                    Evaluation.comparison.is_(None),
                    AgentRun.baseline["baselineDecisionAt"].as_string().is_not(None),
                    AgentRun.slot < now - HORIZON - GRACE,
                    Evaluation.status.not_in(["QUEUED", "DISPATCHED"]),
                )
                .order_by(AgentRun.slot, Evaluation.id)
                .limit(12)
            )
        ).all()
    for e, r in work:
        outcome = await measure(e, r, now)
        if outcome:
            async with sessions.begin() as db:
                await db.execute(
                    update(Evaluation)
                    .where(
                        Evaluation.id == e.id,
                        Evaluation.comparison.is_(None),
                        Evaluation.status == e.status,
                    )
                    .values(comparison=outcome)
                )


async def report(db, user, account, start, end, cursor=None):
    if end < start or (end - start).days > 30:
        raise HTTPException(422, {"error": "COMPARISON_RANGE_MAX_31_DAYS"})
    await require_account(db, account, user.scope)
    params = dict(
        event_version=VERSION,
        s=user.scope,
        owner=user.id,
        acct=account,
        lo=datetime.combine(start, time.min, ET),
        hi=datetime.combine(end + timedelta(days=1), time.min, ET),
    )
    # One SQL statement/snapshot. Stream minimal per-symbol data rather than loading
    # a month of full baseline documents into application memory.
    query = text("""select r.id, r.slot, r.baseline->>'asOf' as asof_time,
        r.baseline->>'baselineDecisionAt' as base_time,x->>'symbol' as symbol,x->>'state' as state,
        x->>'reason' as reason,x->>'signalId' as base_id,e.signal,e.status,e.reason as stop,
        e.finding->>'verdict' as verdict,e.decided_at,e.expires,e.comparison
      from strategy_agent_runs r join strategy_activations a on a.id=r.activation
      left join lateral jsonb_array_elements(r.baseline::jsonb->'items') x on true
      left join strategy_evaluations e on e.run=r.id and x->>'state'='CONFIRMED'
        and e.signal=encode(sha256(convert_to('[' || to_json(r.id)::text || ',' || to_json(x->>'signalId')::text || ']','UTF8')),'hex')
      where r.scope=:s and a.scope=:s and a.actor=:owner and a.account_id=:acct and a.mode='PAPER'
      and coalesce(r.baseline->>'selectionVersion',:event_version)=:event_version
      and r.slot>=:lo and r.slot<:hi order by r.slot,r.id,symbol""")
    run_ids = set()
    seen = set()
    usable = set()
    counts = Counter()
    stops = Counter()
    stages = Counter()
    arms = {"baseline": Counter(), "hermes": Counter()}
    pnl = {a: D(0) for a in arms}
    page = []
    after = cursor is None
    more = False
    async for r in (await db.stream(query, params)).mappings():
        run_ids.add(r["id"])
        sym = r["symbol"]
        if not sym:
            continue
        seen.add(sym)
        counts["symbolObservations"] += 1
        if (
            r["state"] in {"CONFIRMED", "INVALIDATED", "WATCHING"}
            and r["reason"] != "WAIT_FOR_FIRST_COMPLETED_POST_RANGE_BAR"
        ):
            usable.add(sym)
            counts["usableObservations"] += 1
        if r["state"] != "CONFIRMED":
            continue
        counts["breakouts"] += 1
        sid = digest([r["id"], r["base_id"]])
        selected = r["status"] == "ACCEPTED" and r["verdict"] == "SUPPORTED"
        counts["advanced"] += int(selected)
        why = r["stop"] or r["status"] or "MISSING_EVALUATION"
        stops[why] += 1
        stages[
            "ADVANCED"
            if selected
            else "NEWS"
            if why.startswith(("NEWS_", "ISSUER_NEWS_"))
            else "PENDING"
            if r["status"] in ("DISPATCHED", "QUEUED")
            else "HERMES"
            if why.startswith(("HERMES_", "ISSUER_EVENT_"))
            else "OTHER_OR_EXPIRED"
        ] += 1
        asof = datetime.fromisoformat(r["asof_time"])
        bt = datetime.fromisoformat(r["base_time"]) if r["base_time"] else None
        record = r["comparison"] or {
            a: dict(
                state="NOT_SELECTED"
                if a == "hermes" and not selected and r["status"] not in {"QUEUED", "DISPATCHED"}
                else "DECISION_TIME_UNKNOWN"
                if bt is None
                else "AWAITING_MEASUREMENT"
            )
            for a in arms
        }
        for a in arms:
            state = record[a]["state"]
            arms[a][state] += 1
            if state == "MODELED_CLOSED":
                pnl[a] += D(record[a]["netPnlUsd"])
        if after and len(page) < 100:
            page.append(
                dict(
                    runId=r["id"],
                    signalId=sid,
                    baselineSignalId=r["base_id"],
                    symbol=sym,
                    asOf=asof,
                    baselineDecisionAt=bt,
                    decisionAt=r["decided_at"],
                    advanced=selected,
                    reason=why,
                    decisionLatencyMs=int((r["decided_at"] - asof).total_seconds() * 1000)
                    if r["decided_at"]
                    else None,
                    baselineLatencyMs=int((bt - asof).total_seconds() * 1000) if bt else None,
                    outcome=record,
                )
            )
        elif after:
            more = True
        elif sid == cursor:
            after = True
    if not after:
        raise HTTPException(400, {"error": "INVALID_CURSOR"})
    return dict(
        strategyVersion=VERSION,
        protocol=POLICY,
        accountId=account,
        start=start,
        end=end,
        runs=len(run_ids),
        uniqueSymbols=len(seen),
        uniqueSymbolsWithUsableData=len(usable),
        symbolObservations=counts["symbolObservations"],
        usableObservations=counts["usableObservations"],
        breakouts=counts["breakouts"],
        advanced=counts["advanced"],
        decisionReasons=dict(stops),
        decisionStages=dict(stages),
        arms={
            a: dict(
                states=dict(arms[a]),
                modeledNetUsd=str(pnl[a]) if arms[a]["MODELED_CLOSED"] else None,
            )
            for a in arms
        },
        candidates=page,
        nextCursor=page[-1]["signalId"] if more else None,
        qualification="RESEARCH_ONLY",
        executionAuthority="NONE",
    )
