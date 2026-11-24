"""BT1/BT3. GET-only reconciliation. A successful check is evidence, never a grant."""

import json
import re
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal as D

from sqlalchemy import text

from app.brokers import alpaca_paper as paper
from app.brokers import momentum_updates as ws
from app.brokers.mechanical_reader import ReceiptReader
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import dated_trial
from app.services.validation_book import account_sample, no_competing_reservations

VERSION = "PAPER_QUARANTINE_RECONCILIATION_V1"
WRITER = "alt_paper_receipts"


def window(phase, ctx, at):
    opening = paper.stamp(ctx["opening"])
    day = opening.astimezone(m.ET).date()
    if day != dated_trial.DAY or opening != dated_trial.OPEN:
        raise ValueError("ORIGINAL_SESSION_CHANGED")
    if phase == "CLOSE":
        if at.astimezone(m.ET).date() != day or at < datetime.combine(day, time(16, 5), m.ET):
            raise ValueError("ORIGINAL_1605_CLOSE_REQUIRED")
    elif phase == "PREFLIGHT":
        start = paper.stamp(ctx["nextOpening"]).astimezone(m.ET)
        if (
            start.date() <= day
            or start.time() != time(9, 30)
            or start.date() not in m.schedule(start.date(), start.date())
            or not start - timedelta(minutes=5) <= at < start - timedelta(minutes=4)
        ):
            raise ValueError("SUCCESSOR_PREFLIGHT_WINDOW_REQUIRED")
    else:
        raise ValueError("UNKNOWN_CHECK_PHASE")


async def context(db, original, phase):
    row = (
        (
            await db.execute(
                text("""
        SELECT p.native,t.scope,t.desk,t.terms,t.client_id,h.handoff_status,s.baseline,
               g.generation, e.generation AS epoch,v.successor,v.successor_client,v.proposal
        FROM standing_probes p JOIN paper_validation_tickets t ON t.id=p.ticket
        JOIN standing_grants g ON (g.id,g.native,g.scope,g.desk)=
            (t.activation,p.native,t.scope,t.desk) AND p.grant_id=g.id
        JOIN standing_sleeves s ON (s.scope,s.desk,s.native)=(g.scope,g.desk,g.native)
        JOIN paper_validation_handoff_status h ON h.id=t.id
        LEFT JOIN paper_validation_epochs e ON e.scope=t.scope
        LEFT JOIN mechanical_pairs_v2 v ON v.original=t.id AND v.native=p.native
        WHERE t.id=:i AND g.term=:term"""),
                dict(i=original, term=dated_trial.TERM),
            )
        )
        .mappings()
        .one()
    )
    terms = row["terms"]
    native = row["native"]
    acct = await db.get(Account, row["desk"])
    if (
        digest(terms) != original
        or terms["native"] != native
        or terms["scope"] != row["scope"]
        or terms["desk"] != row["desk"]
        or terms["order"]["kind"] != "MECHANICAL"
        or row["scope"] != settings.gate_scope
        or native != settings.MOMENTUM_VALIDATION_ACCOUNT_ID
        or acct.scope != row["scope"]
        or acct.broker_account_ref != native
        or row["client_id"] != "pv-" + original[:40]
        or terms["order"]["symbol"] != "AAPL"
        or terms["order"]["qty"] != 1
    ):
        raise ValueError("RECEIPT_IDENTITY_CONFLICT")
    paper.assert_binding(acct)
    result = dict(
        original=original,
        native=native,
        scope=row["scope"],
        desk=row["desk"],
        opening=terms["order"]["validFrom"],
        asset=terms["order"]["asset"],
        originalClient=row["client_id"],
        external=row["baseline"]["externalAssets"],
        generation=row["generation"],
        epoch=row["epoch"],
        handoff=row["handoff_status"],
    )
    if phase == "PREFLIGHT":
        successor = row["successor"]
        proposal = row["proposal"]
        if (
            not successor
            or digest(proposal) != successor
            or proposal["original"] != original
            or any(proposal[k] != result[k] for k in ("scope", "desk", "native"))
            or proposal["order"]["asset"] != result["asset"]
            or proposal["order"]["symbol"] != "AAPL"
            or proposal["order"]["qty"] != 1
            or proposal["order"]["kind"] != "MECHANICAL"
            or row["successor_client"] != "pv2-" + successor[:40]
        ):
            raise ValueError("RECEIPT_SUCCESSOR_CONFLICT")
        result.update(
            successor=successor,
            successorClient=row["successor_client"],
            nextOpening=proposal["order"]["validFrom"],
        )
    return result


def evidence_ref(value):
    # Broker financial fields can be exact JSON decimals. Do not round via float.
    def normalize(x):
        if isinstance(x, D):
            return str(x)
        raise TypeError("UNSUPPORTED_EVIDENCE")

    return digest(json.loads(json.dumps(value, default=normalize)))


async def observe(ctx, phase, reader, clock):
    start = clock()
    window(phase, ctx, start)
    native = ctx["native"]
    initial = await reader("/account")
    paper.check_identity(initial, native)
    parents = {}
    for client in [ctx["originalClient"]] + (
        [ctx["successorClient"]] if phase == "PREFLIGHT" else []
    ):
        parent = await reader.parent(client)
        parents[client] = "EXACT_404" if parent is None else evidence_ref(parent)
    since = datetime.combine(dated_trial.DAY, time.min, m.ET)
    params = dict(status="all", nested="true", limit=500, after=since.isoformat())
    orders = await reader("/orders", params, shape=list)
    scoped = await reader("/orders", params | dict(symbols="AAPL"), shape=list)
    if max(len(orders), len(scoped)) >= 500:
        raise ValueError("TRUNCATED_ORDER_HISTORY")
    snap = await account_sample(native, read=reader, clock=clock)
    broker = await reader("/clock")
    final = await reader("/account")
    paper.check_identity(final, native)
    end = clock()
    stamp = paper.stamp(broker["timestamp"])
    window(phase, ctx, end)
    window(phase, ctx, stamp)
    if (
        not end - timedelta(seconds=5) <= start <= snap["start"] <= snap["at"] <= end
        or not end - timedelta(seconds=5) <= stamp <= end
        or broker["is_open"] is not False
        or not snap["reconciled"]
        or any(D(a["cash"]) != D(snap["bookedCash"]) for a in (initial, final))
        or phase == "PREFLIGHT"
        and paper.stamp(broker["next_open"]) != paper.stamp(ctx["nextOpening"])
    ):
        raise ValueError("CHECK_BOOK_OR_CLOCK_CHANGED")
    unexpected = [
        r["id"]
        for r in snap["activities"]
        if (
            paper.stamp(r["transaction_time"]) >= since
            if r["activity_type"] == "FILL"
            else r["date"] >= since.date().isoformat()
        )
    ]
    clean = (
        all(v == "EXACT_404" for v in parents.values())
        and not orders
        and not scoped
        and not snap["openOrderIds"]
        and not unexpected
        and snap["externalAssets"] == ctx["external"]
        and ctx["asset"] not in snap["externalAssets"]
        and not any(r["symbol"] == "AAPL" for r in snap["positions"])
    )
    return dict(
        outcome="CONSISTENT" if clean else "BLOCKED",
        lookups=parents,
        observedFrom=start.isoformat(),
        observedAt=end.isoformat(),
        brokerAt=stamp.isoformat(),
        orderHistoryFrom=since.isoformat(),
        allOrderCount=len(orders),
        aaplOrderCount=len(scoped),
        allOrdersRef=evidence_ref(orders),
        aaplOrdersRef=evidence_ref(scoped),
        openOrdersRef=evidence_ref(snap["orders"]),
        positionsRef=evidence_ref(snap["positions"]),
        inventory=snap["externalAssets"],
        activitiesRef=evidence_ref(snap["activities"]),
        activityCount=len(snap["activities"]),
        unexpectedCount=len(unexpected),
        bookedCash=snap["bookedCash"],
        availableCash=snap["availableCash"],
    )


async def verified(db, ctx, phase, previous=None):
    row = (
        (
            await db.execute(
                text("""
        SELECT r.ref,r.body,r.previous,r.writer,c.successor,c.started_at,r.recorded_at
        FROM mechanical_check_results r
        JOIN mechanical_check_claims c USING(original,phase)
        WHERE original=:i AND phase=:phase"""),
                dict(i=ctx["original"], phase=phase),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        raise ValueError("COMMITTED_RECEIPT_REQUIRED")
    b = row["body"]
    bound = (
        ctx
        if phase == "PREFLIGHT"
        else {
            k: v for k, v in ctx.items() if k not in ("successor", "successorClient", "nextOpening")
        }
    )
    if (
        row["writer"] != WRITER
        or row["ref"] != digest(b)
        or b["version"] != VERSION
        or b["phase"] != phase
        or row["successor"] != bound.get("successor")
        or b["context"] != bound
        or b["original"] != bound["original"]
        or row["previous"] != previous
        or b["previous"] != previous
        or b["outcome"] != "CONSISTENT"
        or b["context"]["handoff"] != "UNKNOWN_IN_FLIGHT"
        or b["context"]["epoch"] != 0
        or b["context"]["generation"] != 0
        or b["lookups"]
        != {bound[k]: "EXACT_404" for k in ("originalClient", "successorClient") if k in bound}
        or any(b[k] != 0 for k in ("allOrderCount", "aaplOrderCount", "unexpectedCount"))
        or any(b[k] != digest([]) for k in ("allOrdersRef", "aaplOrdersRef", "openOrdersRef"))
        or b["inventory"] != bound["external"]
        or bound["asset"] in b["inventory"]
    ):
        raise ValueError("RECEIPT_NOT_CONSISTENT")
    end = paper.stamp(b["observedAt"])
    for at in (row["started_at"], row["recorded_at"]):
        window(phase, bound, at)
    if not (
        row["started_at"]
        <= paper.stamp(b["observedFrom"])
        <= end
        <= row["recorded_at"]
        <= row["started_at"] + timedelta(seconds=10)
    ):
        raise ValueError("RECEIPT_DATABASE_CLOCK_CONFLICT")
    for key in ("brokerAt", "observedFrom", "observedAt"):
        at = paper.stamp(b[key])
        window(phase, bound, at)
        if not end - timedelta(seconds=5) <= at <= end:
            raise ValueError("RECEIPT_INTERVAL_INVALID")
    return row["ref"]


async def chain(db, original, now):
    """Receipt prerequisite for a future gateway, not entry eligibility."""
    ctx = await context(db, original, "PREFLIGHT")
    opening = paper.stamp(ctx["nextOpening"])
    close = await verified(db, ctx, "CLOSE")
    pre = await verified(db, ctx, "PREFLIGHT", close)
    body = await db.scalar(
        text("select body from mechanical_check_results where ref=:r"), dict(r=pre)
    )
    earlier = await db.scalar(
        text("select body from mechanical_check_results where ref=:r"), dict(r=close)
    )
    if (
        not opening <= now < opening + timedelta(minutes=1)
        or any(body[k] != earlier[k] for k in ("activitiesRef", "activityCount", "bookedCash"))
        or not ws.updates.connected
        or ws.updates.native != ctx["native"]
        or body["boot"] != dated_trial.BOOT
        or body["streamGeneration"] != ws.updates.generation
        or await db.scalar(
            text("""select exists(select 1 from mechanical_observations_v2
            where native=:n and blocked)"""),
            dict(n=ctx["native"]),
        )
    ):
        raise ValueError("SUCCESSOR_CHECK_CHAIN_INVALIDATED")
    return close, pre


async def owner_review(db, original):
    """Read-only, prospective owner terms. No issuer, grant row or executable intent."""
    from app.services.validation_exit_recovery import exact

    ctx = await context(db, original, "PREFLIGHT")
    close = await verified(db, ctx, "CLOSE")
    row = (
        (
            await db.execute(
                text("""select t.terms->'order' as old,v.proposal->'order' as new
        from mechanical_pairs_v2 v join paper_validation_tickets t on t.id=v.original
        where v.original=:i and v.successor=:s"""),
                dict(i=original, s=ctx["successor"]),
            )
        )
        .mappings()
        .one()
    )
    order = row["new"]
    window("PREFLIGHT", ctx, paper.stamp(ctx["nextOpening"]) - timedelta(minutes=5))
    due, cutoff = exact(order)
    start = paper.stamp(ctx["nextOpening"])
    cancel = start.astimezone(m.ET).replace(hour=10, minute=0)
    image = settings.PAPER_EXECUTOR_IMAGE
    if (
        not re.fullmatch(r"sha256:[0-9a-f]{64}", image or "")
        or order["side"] != "buy"
        or order["orderClass"] != "bracket"
        or order["tif"] != "gtc"
        or order["extendedHours"] is not False
        or order["timeExit"]["allowMarketFallback"]
        or order.get("standingPricing") != "ATR14_2R"
        or paper.stamp(order["cancelAt"]) != cancel
    ):
        raise ValueError("SUCCESSOR_REVIEW_TERMS_INVALID")
    cash = risk = D(0)
    for b in row.values():
        limit, stop, target, fee = (
            D(paper.amount(b[k])) for k in ("limit", "stop", "target", "feeBound")
        )
        if not 0 < stop < limit < target or limit > 5000 or limit - stop + fee > 125:
            raise ValueError("SUCCESSOR_REVIEW_BUDGET_INVALID")
        cash += limit + fee
        risk += limit - stop + fee
    terms = dict(
        profile="QUARANTINED_MECHANICAL_REVIEW_V1",
        mode="PAPER",
        endpoint=paper.PAPER,
        release=image,
        scope=ctx["scope"],
        desk=ctx["desk"],
        native=ctx["native"],
        stopEpoch=ctx["epoch"],
        closeReceipt=close,
        original=original,
        originalClient=ctx["originalClient"],
        successor=ctx["successor"],
        successorClient=ctx["successorClient"],
        asset=ctx["asset"],
        symbol="AAPL",
        acceptedUncertainty="ORIGINAL_TRANSMISSION_UNKNOWN_ONE_POSSIBLE_SHARE",
        originalExitAuthority="KEEP_ORIGINAL_EXIT_TERMS",
        maxShares=2,
        cashIncludingFees=str(cash),
        plannedStopLossIncludingFees=str(risk),
        entryFrom=start.isoformat(),
        entryUntil=(start + timedelta(minutes=1)).isoformat(),
        cancelAt=cancel.isoformat(),
        exitFrom=due.isoformat(),
        exitUntil=cutoff.isoformat(),
        recoveryUntil=order["timeExit"]["recoveryUntil"],
        renewal="NONE",
    )
    return dict(terms=terms, ref=digest(terms), authorized=False)


async def capture(original, phase):
    """Internal command entry. No externally supplied observations, clock, or approval."""
    return await _capture(
        original, phase, async_session_factory, ReceiptReader, lambda: datetime.now(UTC)
    )


async def stream_witness(db, native):
    """Observe the dedicated worker's lock from the unprivileged collector."""
    label = await db.scalar(
        text("""with k as (select hashtextextended(:key,0) as i)
        select a.application_name from pg_locks l join pg_stat_activity a using(pid)
        cross join k where l.locktype='advisory' and l.mode='ExclusiveLock' and l.granted
        and l.database=(select oid from pg_database where datname=current_database())
        and l.objsubid=1 and l.classid::bigint=((i>>32)&4294967295)
        and l.objid::bigint=(i&4294967295) and a.usename='alt_paper_executor'"""),
        dict(key="pv2-stream:" + native),
    )
    match = re.fullmatch(r"pv2:([a-f0-9]{32}):([1-9][0-9]{0,17})", label or "")
    if not match:
        raise ValueError("STREAM_NOT_BOUND")
    return match[1], int(match[2])


async def _capture(original, phase, sessions, reader_factory, clock, *, witness=stream_witness):
    kw = dict(i=original, phase=phase)
    async with sessions.begin() as db:
        if not await db.scalar(
            text("""SELECT current_user=session_user
            AND current_user=:role AND NOT
            (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls OR rolreplication)
            AND NOT EXISTS(SELECT 1 FROM pg_auth_members WHERE member=r.oid)
            AND NOT has_schema_privilege('public','CREATE')
            AND NOT has_database_privilege(current_database(),'CREATE')
            AND NOT EXISTS(SELECT 1 FROM pg_class c WHERE c.relnamespace='public'::regnamespace
                AND c.relkind IN ('r','p','v') AND (c.relowner=r.oid
                OR has_table_privilege(c.oid,'DELETE,TRUNCATE,TRIGGER')
                OR has_any_column_privilege(c.oid,'UPDATE,REFERENCES')
                OR (c.relname NOT IN ('mechanical_check_claims','mechanical_check_results')
                    AND has_any_column_privilege(c.oid,'INSERT'))))
            AND NOT has_column_privilege('mechanical_check_claims','started_at','INSERT')
            AND NOT has_column_privilege('mechanical_check_results','recorded_at','INSERT')
            AND NOT EXISTS(SELECT 1 FROM pg_proc f JOIN pg_namespace n ON n.oid=f.pronamespace
                WHERE n.nspname NOT IN ('pg_catalog','information_schema')
                AND (f.proowner=r.oid OR (f.prosecdef AND has_function_privilege(f.oid,'EXECUTE'))))
            FROM pg_roles r WHERE rolname=current_user"""),
            dict(role=WRITER),
        ):
            raise ValueError("DIRECT_RECEIPT_LOGIN_REQUIRED")
        ctx = await context(db, original, phase)
        window(phase, ctx, clock())
        previous = await verified(db, ctx, "CLOSE") if phase == "PREFLIGHT" else None
        started = await db.scalar(
            text("""INSERT INTO mechanical_check_claims(original,phase,successor)
            VALUES (:i,:phase,:new) RETURNING started_at"""),
            kw | dict(new=ctx.get("successor")),
        )
        window(phase, ctx, started)
    # A crash after commit consumes this phase; another boot cannot replace its result.
    body = dict(version=VERSION, phase=phase, context=ctx, previous=previous, original=original)
    try:
        if ctx["epoch"] != 0 or ctx["generation"] != 0 or ctx["handoff"] != "UNKNOWN_IN_FLIGHT":
            raise ValueError("ORIGINAL_NO_LONGER_QUARANTINED")
        if phase == "PREFLIGHT":
            async with sessions() as db:
                boot, gen = await witness(db, ctx["native"])
            body.update(boot=boot, streamGeneration=gen)
        reader = reader_factory()
        try:
            result = await observe(ctx, phase, reader, clock)
        finally:
            await reader.close()
        body.update(result)
    except Exception as exc:
        reason = (
            str(exc)
            if isinstance(exc, ValueError) and re.fullmatch("[A-Z_]{1,80}", str(exc))
            else type(exc).__name__
        )
        body.update(outcome="BLOCKED", reason=reason, failedAt=clock().isoformat())
    async with sessions.begin() as db:
        try:
            if ctx != await context(db, original, phase):
                raise ValueError("BINDING_CHANGED")
            if phase == "PREFLIGHT":
                if (body.get("boot"), body.get("streamGeneration")) != await witness(
                    db, ctx["native"]
                ):
                    raise ValueError("STREAM_CHANGED")
                close_body = await db.scalar(
                    text("""
                    SELECT body FROM mechanical_check_results WHERE ref=:r"""),
                    dict(r=previous),
                )
                if any(
                    body.get(k) != close_body[k]
                    for k in ("activitiesRef", "activityCount", "bookedCash")
                ):
                    raise ValueError("CLOSE_HISTORY_CHANGED")
                await no_competing_reservations(db, ctx["desk"], ctx["native"])
                if await db.scalar(
                    text("""SELECT EXISTS(SELECT 1 FROM mechanical_observations_v2
                    WHERE native=:n AND blocked)"""),
                    dict(n=ctx["native"]),
                ):
                    raise ValueError("PAIR_LATCHED")
            window(phase, ctx, clock())
        except (ValueError, KeyError) as exc:
            body["outcome"] = "BLOCKED"
            body.setdefault(
                "reason", str(exc) if isinstance(exc, ValueError) else "INCOMPLETE_CHECK"
            )
        ref = digest(body)
        await db.execute(
            text("""INSERT INTO mechanical_check_results(original,phase,ref,body,previous)
            VALUES(:i,:phase,:ref,cast(:b as jsonb),:prev)"""),
            kw | dict(ref=ref, b=json.dumps(body), prev=previous),
        )
    return ref
