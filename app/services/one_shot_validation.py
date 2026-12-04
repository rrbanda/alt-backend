"""AR-002/E04: exact terms and allowed commands for a separately authorized Paper validation.

These checks confer no dispatch rights. The executor must also verify the committed
owner receipt, account-wide admission, shared slot and a previously unused DB claim.
"""

import json
import re
from datetime import datetime, time, timedelta
from decimal import ROUND_CEILING
from decimal import Decimal as D
from uuid import UUID

from sqlalchemy import text

from app.brokers.alpaca_paper import stamp
from app.research.alt_mom import ET, schedule
from app.research.decisions import digest
from app.services.bracket_certification import VALIDATION as PROFILE

CENT = D(".01")


def freeze_terms(*, native, desk, image, epoch, asset, quote, market_clock, now, ceiling, fee):
    """Review an exact limit/stop/target for the current eligible session. No writes."""
    local = now.astimezone(ET)
    close = schedule(local.date(), local.date()).get(local.date())
    start = datetime.combine(local.date(), time(10), ET)
    end = start + timedelta(minutes=5)
    if (
        now.utcoffset() is None
        or not close
        or market_clock["is_open"] is not True
        or stamp(market_clock["next_close"]) != close
        or not start <= now < end <= close
        or not start <= stamp(market_clock["timestamp"]) <= now
        or now - stamp(market_clock["timestamp"]) > timedelta(seconds=2)
    ):
        raise ValueError("VALIDATION_REGULAR_SESSION_REQUIRED")
    if (
        str(UUID(native)) != native
        or not native.endswith("7e7f")
        or not desk
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
        or type(epoch) is not int
        or epoch < 0
        or str(UUID(asset["id"])) != asset["id"]
        or asset["symbol"] != "GILD"
        or asset["class"] != "us_equity"
        or asset["status"] != "active"
        or asset["tradable"] is not True
    ):
        raise ValueError("VALIDATION_IDENTITY_CHANGED")
    q = quote["quote"]
    bid, ask, cap, reserve = (D(str(x)) for x in (q["bp"], q["ap"], ceiling, fee))
    if (
        not all(x.is_finite() for x in (bid, ask, cap, reserve))
        or not 1 <= bid <= ask <= cap <= 250
        or ask != ask.quantize(CENT)
        or cap != cap.quantize(CENT)
        or (ask - bid) / bid > D(".0015")
        or reserve <= 0
        or quote["symbol"] != "GILD"
        or q.get("c") != ["R"]
        or (q.get("bx"), q.get("ax")) != ("V", "V")
        or min(D(str(q["as"])), D(str(q["bs"]))) < 1
        or not max(start, now - timedelta(seconds=2)) <= stamp(q["t"]) <= now
    ):
        raise ValueError("VALIDATION_EXACT_IEX_QUOTE_REQUIRED")
    stop = (ask * D(".99")).quantize(CENT, rounding=ROUND_CEILING)
    target = ask + 2 * (ask - stop)
    if not 0 < stop < ask < target or ask - stop + reserve > D(3):
        raise ValueError("VALIDATION_RISK_CAP")
    return dict(
        profile=PROFILE,
        scope="paper:local-strategy-shadow",
        mode="PAPER",
        native=native,
        desk=desk,
        asset=asset["id"],
        symbol="GILD",
        qty=1,
        image=image,
        epoch=epoch,
        session=str(local.date()),
        fromET=start.isoformat(),
        untilET=end.isoformat(),
        issued=now.isoformat(),
        quoteAt=q["t"],
        entryLimit=str(ask),
        stop=str(stop),
        target=str(target),
        maxEntryUsd=str(cap),
        feeReserveUsd=str(reserve),
        maxPlannedRiskUsd="3.00",
        attempts=1,
        orderClass="bracket",
        tif="gtc",
        resultClass="EXECUTION_VALIDATION_ONLY",
        cancelWhollyUnfilledAfterSeconds=120,
    )


def enforce_command(terms, ref, command, *, now, book, claims, first_attempt_at=None):
    """Secondary write allowlist; verify again immediately before a committed handoff."""
    if terms.get("profile") != PROFILE or terms.get("mode") != "PAPER" or digest(terms) != ref:
        raise ValueError("VALIDATION_EXACT_RECEIPT_REQUIRED")
    kind = command["kind"]
    if kind == "ENTRY":
        if claims or command.get("qty") != 1 or command.get("limit") != terms["entryLimit"]:
            raise ValueError("VALIDATION_SINGLE_EXACT_ENTRY_REQUIRED")
        if (
            not stamp(terms["fromET"]) <= now < stamp(terms["untilET"])
            or book["owned"] != 0
            or book["workingIds"]
            or not book["isOpen"]
            or book["ask"] != D(terms["entryLimit"])
            or now >= book["quoteUntil"]
            or not D(terms["stop"]) < book["bid"] <= book["ask"]
            or (book["ask"] - book["bid"]) / book["bid"] > D(".0015")
        ):
            raise ValueError("VALIDATION_ENTRY_CHANGED")
    elif kind == "CANCEL_PARENT":
        parents = [(cid, c) for cid, c in claims.items() if c["kind"] == "ENTRY"]
        if len(claims) != 1 or len(parents) != 1 or first_attempt_at is None:
            raise ValueError("VALIDATION_CANCEL_ALREADY_CLAIMED_OR_UNKNOWN")
        cid, _ = parents[0]
        p = book["orders"].get(cid)
        if (
            not p
            or p["id"] != command["key"]
            or p["client_order_id"] != cid
            or p["status"] not in ("new", "accepted")
            or p["asset_id"] != terms["asset"]
            or p["symbol"] != terms["symbol"]
            or p["order_class"] != "bracket"
            or p["side"] != "buy"
            or D(p["qty"]) != 1
            or D(p["filled_qty"]) != 0
            or book["owned"] != 0
            or p["id"] not in book["workingIds"]
            or now < first_attempt_at + timedelta(seconds=120)
            or any(f.get("order_id") == p["id"] for f in book["activities"])
        ):
            raise ValueError("VALIDATION_PARENT_NOT_WHOLE_UNFILLED")
    else:
        raise ValueError("VALIDATION_NATIVE_EXIT_ONLY")


async def review(db, desk, *, ceiling, clock):
    """Authenticated read-only broker preflight; commits at most a non-executable preview."""
    from app.brokers import alpaca_paper as paper
    from app.brokers.mechanical_reader import ReceiptReader
    from app.config import settings as s
    from app.services import auto_ranked_pilot as pilot
    from app.services import standing_grant as grants
    from app.services.pilot_risk_epoch import load
    from app.services.protected_commissioning import account_partition
    from app.services.validation_book import account_sample

    await grants.require_control_login(db)
    n = s.MOMENTUM_VALIDATION_ACCOUNT_ID
    epoch = await load(db, s.gate_scope, desk, n)
    if not epoch or not epoch.get("legacyCommissioning"):
        raise ValueError("VALIDATION_EXISTING_RISK_EPOCH_REQUIRED")
    # Health interlock only. Do not use the standing grant as a validation consent.
    active = await grants.active(db, s.gate_scope, desk, n, clock())
    hold = await pilot.original_hold(db, s.gate_scope, desk, n)
    reader = ReceiptReader()
    try:
        book = await account_sample(n)
        partition = await account_partition(
            db, epoch["legacyCommissioning"], hold, book, reader, clock
        )
        if (
            partition["rankedOutstanding"]
            or partition["legacyLot"]["owned"]
            or book["openOrderIds"]
        ):
            raise ValueError("VALIDATION_FLAT_STRATEGY_BOOK_REQUIRED")
        if await db.scalar(
            text("""select exists(select from momentum_run_positions p join accounts a
            on a.id=p.account_id where a.broker_account_ref=:n and p.state not in ('CLOSED','ENTRY_SKIPPED'))"""),  # noqa: E501
            {"n": n},
        ):
            raise ValueError("VALIDATION_SLOT_OCCUPIED")
        from app.services.pilot_cost_ledger import loss_headroom

        if D(book["availableCash"]) - D(hold["cashHoldUsd"]) < D(str(ceiling)) + D(
            ".06"
        ) or loss_headroom(partition["v2Ledger"], clock().astimezone(ET).date()) - D(3) <= -D(25):
            raise ValueError("VALIDATION_CAPACITY_REQUIRED")
        asset = await paper.read("/assets/GILD")
        from app.services import free_paper, ranked_opening
        from app.services.instrument_underwriting import priced_terms

        day = clock().astimezone(ET).date()
        previous = max(k for k in schedule(day - timedelta(days=15), day) if k < day)
        archive = ranked_opening.archive(previous, complete=False)
        meta = await free_paper.terms(
            n, asset["id"], "GILD", clock(), free_paper.directory(archive), archive.universeRef
        )
        quote = await paper.read("/stocks/GILD/quotes/latest", dict(feed="iex"), market=True)
        clk = await reader("/clock")
    finally:
        await reader.close()
    a = freeze_terms(
        native=n,
        desk=desk,
        image=s.PAPER_EXECUTOR_IMAGE,
        epoch=active["generation"],
        asset=asset,
        quote=quote,
        market_clock=clk,
        now=clock(),
        ceiling=ceiling,
        fee=max(D(".06"), D(priced_terms(meta, D(str(quote["quote"]["ap"])), 1)["feeUsd"])),
    )
    a.update(
        riskBaseline=digest(epoch),
        safetyAnchor=active["id"],
        underwriting=meta,
        riskReview=digest(partition["v2Ledger"]),
        historicalHold=digest(hold),
        cancelPolicy="WHOLLY_UNFILLED_PARENT_ONLY",
        uncertain="LOOKUP_ONLY_HALT",
        stopRiskDisclosure="STOP_CAN_FILL_BELOW_TRIGGER",
        testBudget="SHARED_SINGLE_PAPER_ENTRY_ATTEMPT_AND_SLOT",
    )
    ref = digest(a)
    await db.execute(
        text("""insert into validation_once_reviews(ref,native,desk,scope,body)
        values(:r,:n,:d,:s,cast(:b as jsonb)) on conflict(ref) do nothing"""),
        dict(r=ref, n=n, d=desk, s=s.gate_scope, b=json.dumps(a)),
    )
    return dict(ref=ref, terms=a)


async def accept(db, desk, packet, displayed, host_uid, now):
    """Separate local approval, never called by preview, supervisor or ranked worker."""
    from app.config import settings as s
    from app.services import pilot_pending
    from app.services import standing_grant as grants

    await grants.require_control_login(db)
    if type(host_uid) is not int or host_uid <= 0 or digest(packet) != displayed:
        raise ValueError("EXPLICIT_LOCAL_VALIDATION_REVIEW_REQUIRED")
    await pilot_pending.fence(db, s.gate_scope)
    n = s.MOMENTUM_VALIDATION_ACCOUNT_ID
    saved = await db.scalar(
        text("""select body from validation_once_reviews where ref=:r and
        issuer='alt_paper_control' and scope=:s and native=:n and desk=:d"""),
        dict(r=displayed, s=s.gate_scope, d=desk, n=n),
    )
    if (
        saved != packet
        or packet["image"] != s.PAPER_EXECUTOR_IMAGE
        or not stamp(packet["issued"])
        <= now
        < min(
            stamp(packet["issued"]) + timedelta(seconds=60),
            stamp(packet["untilET"]),
            stamp(packet["underwriting"]["validUntil"]),
        )
    ):
        raise ValueError("STALE_OR_DIFFERENT_VALIDATION_REVIEW")
    await grants.pinned(db, s.gate_scope, desk, n, pilot_epoch=packet["epoch"])
    if await db.scalar(
        text("""select exists(select from momentum_run_positions p join accounts a
        on a.id=p.account_id where a.broker_account_ref=:n and
        (p.state not in ('CLOSED','ENTRY_SKIPPED') or (p.terms->'plan'->>'entryAt')::timestamptz>=:start
        and exists(select from momentum_writes w where w.position_id=p.id
                   and w.command->>'kind'='ENTRY')))"""),
        dict(n=n, start=datetime.combine(now.astimezone(ET).date(), time(0), ET)),
    ):
        raise ValueError("VALIDATION_SESSION_OR_SLOT_USED")
    await db.execute(
        text("""insert into validation_once_consents(ref,native,host_uid)
        values(:r,:n,:u) on conflict(native) do nothing"""),
        dict(r=displayed, n=n, u=host_uid),
    )
    if (
        await db.scalar(text("select ref from validation_once_consents where native=:n"), {"n": n})
        != displayed
    ):
        raise ValueError("VALIDATION_ALREADY_CONSUMED")
    return displayed


async def receipt(db, ref, desk, native):
    from app.config import settings as s

    row = (
        await db.execute(
            text("""select r.body,c.at from validation_once_consents c
        join validation_once_reviews r using(ref,native) where c.ref=:r and c.native=:n
        and r.desk=:d and r.scope=:s and r.issuer='alt_paper_control' and c.issuer=r.issuer"""),
            dict(r=ref, n=native, d=desk, s=s.gate_scope),
        )
    ).one_or_none()
    if not row or digest(row.body) != ref:
        raise ValueError("SEPARATE_VALIDATION_AUTHORITY_REQUIRED")
    return row.body


async def authorized(db, ref, desk, native, *, entry, now):
    from app.config import settings as s
    from app.services import standing_grant as grants

    body = await receipt(db, ref, desk, native)
    if body["image"] != s.PAPER_EXECUTOR_IMAGE:
        raise ValueError("VALIDATION_RELEASE_CHANGED")
    if entry:
        # Existing recurring authority is a *safety veto* (including a pause).
        # It cannot satisfy the positive validation_once_consents lookup above.
        h = await grants.active(db, s.gate_scope, desk, native, now)
        if (
            h["id"] != body["safetyAnchor"]
            or h["generation"] != body["epoch"]
            or h["policy"]["releaseImage"] != body["image"]
            or not stamp(body["fromET"])
            <= now
            < min(stamp(body["untilET"]), stamp(body["underwriting"]["validUntil"]))
        ):
            raise ValueError("VALIDATION_ENTRY_WINDOW_OR_EPOCH_CHANGED")
    return body


def plan_bound(p, a, ref):
    if (
        p.get("validationConsent") != ref
        or digest(a) != ref
        or p["id"] != ref
        or p.get("standingGrant")
        or p.get("signal")
        or p.get("automation")
        or p["groupMode"] != PROFILE
        or p["account"] != a["native"]
        or p["desk"] != a["desk"]
        or p["scope"] != a["scope"]
        or p["asset"] != a["asset"]
        or p["symbol"] != a["symbol"]
        or p["units"] != a["qty"]
        or p["limit"] != a["entryLimit"]
        or p["stop"] != a["stop"]
        or p["target"] != a["target"]
        or p["feeBoundUsd"] != a["feeReserveUsd"]
    ):
        raise ValueError("VALIDATION_PLAN_CHANGED")


async def admit(db, a, ref, snap, now, *, own=None):
    from app.config import settings as s
    from app.services import auto_ranked_pilot as pilot
    from app.services import standing_sleeve as sleeve
    from app.services import standing_swing as swing
    from app.services.pilot_cost_ledger import loss_headroom
    from app.services.pilot_risk_epoch import load

    n, d = a["native"], a["desk"]
    scope = s.gate_scope
    base = await load(db, scope, d, n)
    hold = await pilot.original_hold(db, scope, d, n)
    if (
        not base
        or digest(base) != a["riskBaseline"]
        or digest(hold) != a["historicalHold"]
        or snap["legacyLot"]["owned"]
        or snap["rankedOutstanding"]
        or snap["openOrderIds"]
    ):
        raise ValueError("VALIDATION_CAPITAL_OR_OWNERSHIP_CHANGED")
    if await db.scalar(
        text("""select exists(
        select from reservations r join accounts a on a.id=r.account_id
        where a.broker_account_ref=:n and r.status='ACTIVE'
        union all select from external_action_slots where native=:n
        union all select from paper_validation_tickets t join accounts a on a.id=t.desk
        where a.broker_account_ref=:n and t.id<>:reserved and
        (t.client_id is not null or not t.revoked and t.expires>:t))"""),
        dict(n=n, reserved=hold["ticket"], t=now),
    ):
        raise ValueError("VALIDATION_COMPETING_COMMITMENT")
    await pilot.admission(
        db,
        scope,
        d,
        n,
        now,
        pilot.CAPS,
        own=own,
        snap=snap,
        hold=hold,
        forward=True,
        legacy=base["legacyCommissioning"],
    )
    # Before reservation: produce a real complete risk mark. Handoff after a
    # committed claim uses the exact, still fresh mark; never fabricate a mark.
    if own is None:
        await sleeve.publish(db, d, n, snap, now)
    mark, markref, _ = await swing.risk_mark(db, d, n, now, digest(base["legacyCommissioning"]))
    risk = D(a["entryLimit"]) - D(a["stop"]) + D(a["feeReserveUsd"])
    cost = D(a["entryLimit"]) + D(a["feeReserveUsd"])
    if (
        min(D(snap["availableCash"]) - D(hold["cashHoldUsd"]), D(mark["freeSleeveCash"])) < cost
        or D(mark["openAndReservedRisk"]) + risk > D(10)
        or risk > D(3)
        or cost > min(D(8750), D(mark["equity"]) * D(".35"))
        or loss_headroom(snap["v2Ledger"], now.astimezone(ET).date()) - risk <= -D(25)
    ):
        raise ValueError("VALIDATION_BUDGET_NOT_AVAILABLE")
    return markref


async def seed(desk, native, sessions, clock):
    """Materialize at most one non-ranked position from a committed, distinct consent."""
    from app.config import settings as s
    from app.models.momentum_worker import MomentumRunPosition as Position
    from app.services import auto_ranked_pilot as pilot
    from app.services import pilot_pending
    from app.services.pilot_risk_epoch import load
    from app.services.validation_book import account_sample

    async with sessions() as db:
        ref = await db.scalar(
            text("""select c.ref from validation_once_consents c
            join validation_once_reviews r using(ref,native)
            where c.native=:n and r.desk=:d and r.body->>'image'=:i
            and cast(r.body->>'untilET' as timestamptz)>:now
            and not exists(select from momentum_run_positions p where p.id=c.ref)"""),
            dict(n=native, d=desk, i=s.PAPER_EXECUTOR_IMAGE, now=clock()),
        )
        if not ref:
            return
        a = await authorized(db, ref, desk, native, entry=True, now=clock())
        epoch = await load(db, s.gate_scope, desk, native)
        hold = await pilot.original_hold(db, s.gate_scope, desk, native)
    snap = await pilot.corroborate(
        sessions,
        s.gate_scope,
        desk,
        native,
        await account_sample(native),
        clock,
        hold=hold,
        legacy=epoch["legacyCommissioning"],
    )
    async with sessions.begin() as db:
        await pilot_pending.fence(db, s.gate_scope)
        now = clock()
        await authorized(db, ref, desk, native, entry=True, now=now)
        if await db.get(Position, ref):
            return
        mark = await admit(db, a, ref, snap, now)
        p = dict(
            id=ref,
            validationConsent=ref,
            ownerTerms=a,
            groupMode=PROFILE,
            resultClass=a["resultClass"],
            account=native,
            desk=desk,
            scope=s.gate_scope,
            asset=a["asset"],
            symbol=a["symbol"],
            units=1,
            limit=a["entryLimit"],
            stop=a["stop"],
            target=a["target"],
            tick=".01",
            feeBoundUsd=a["feeReserveUsd"],
            quoteFeed="iex",
            riskEpoch=epoch["consent"],
            legacyCommissioning=epoch["legacyCommissioning"],
            historicalReservation=hold,
            allocation=mark,
            entryAt=now.isoformat(),
            entryDeadline=min(
                stamp(a["untilET"]), stamp(a["underwriting"]["validUntil"])
            ).isoformat(),
            approvedFrom=a["issued"],
            expires=a["untilET"],
            cancelAt=(now + timedelta(seconds=120)).isoformat(),
            session15=str(now.astimezone(ET).date()),
            cashReserveUsd=hold["cashHoldUsd"],
            otherReservedUsd="0",
            entryAggregateCapUsd="8750",
            underwriting=a["underwriting"],
            occupiedAssets=sorted(snap["externalAssets"]),
            openingOrderIds=[],
            openingEquity=snap["accountEquity"],
        )
        db.add(
            Position(
                id=ref, scope=s.gate_scope, account_id=desk, terms={"plan": p}, state="AUTHORIZED"
            )
        )
        return ref


async def check_write(db, p, cmd, now, book, prior, snap):
    from app.services.auto_ranked_pilot import original_hold
    from app.services.pilot_risk_epoch import load

    ref = p["id"]
    a = await authorized(db, ref, p["desk"], p["account"], entry=cmd["kind"] == "ENTRY", now=now)
    plan_bound(p, a, ref)
    epoch = await load(db, p["scope"], p["desk"], p["account"])
    if (
        not epoch
        or digest(epoch) != a["riskBaseline"]
        or p["riskEpoch"] != epoch["consent"]
        or p["legacyCommissioning"] != epoch["legacyCommissioning"]
        or p["historicalReservation"]
        != await original_hold(db, p["scope"], p["desk"], p["account"])
    ):
        raise ValueError("VALIDATION_ORIGIN_UNVERIFIED")
    first = await db.scalar(
        text("select at from validation_once_attempts where ref=:r"), {"r": ref}
    )
    enforce_command(a, ref, cmd, now=now, book=book, claims=prior, first_attempt_at=first)
    if cmd["kind"] == "ENTRY":
        if snap is None or await admit(db, a, ref, snap, now, own=ref) != p["allocation"]:
            raise ValueError("VALIDATION_OPENING_RISK_CHANGED")
    return True
