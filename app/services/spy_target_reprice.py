"""AR-002/004: one price-only replacement of a native commissioning target."""

import json
from datetime import datetime, time, timedelta
from decimal import Decimal as D
from uuid import UUID

from sqlalchemy import text

from app.brokers.alpaca_paper import stamp
from app.research.alt_mom import ET, schedule
from app.research.decisions import digest
from app.services.spy_smoke import observation

VERSION = "SPY_NATIVE_TARGET_REPRICE_ONCE_V1"


async def review(db, recurring, floor):
    """Derived exclusively from the bound smoke history; no broker access."""
    from app.services.standing_grant import require_control_login

    await require_control_login(db)
    if recurring.get("legacyCommissioning"):
        raise ValueError("COEXISTENCE_IS_OBSERVATION_ONLY")
    row = (
        await db.execute(
            text("""select a.ref,a.body,e.body as entry,p.body as protected
        from spy_smoke_approval a join spy_smoke_events e on e.ref=a.ref and e.event='ENTRY'
        join lateral (select body from spy_smoke_events where ref=a.ref and event like 'READ:%'
          order by at desc limit 1) p on true where a.native=:n and a.body->>'desk'=:d
          and a.issuer='alt_paper_control'"""),
            dict(n=recurring["account"], d=recurring["desk"]),
        )
    ).one()
    if (
        row.ref != digest(row.body)
        or row.protected["state"] != "PROTECTED"
        or row.entry["client"] != "spy-" + row.ref[:40]
        or row.body["scope"] != recurring["scope"]
        or recurring["riskEpochTerms"]["accounting"] != "RECONCILED_PAPER_LEDGER"
    ):
        raise ValueError("ORIGINAL_PROTECTED_SMOKE_REQUIRED")
    p = price(floor)
    terms = row.entry["terms"]
    if p >= price(terms["target"]):
        raise ValueError("FLOOR_MUST_PERMIT_LOWER_TARGET")
    legs = {role: native_id(i) for i, role, _ in row.protected["legs"]}
    local = stamp(recurring["issued"]).astimezone(ET)
    sessions = schedule(local.date(), local.date() + timedelta(days=7))
    eligible_day = next(
        d
        for d in sorted(sessions)
        if d >= local.date() and sessions[d] - timedelta(minutes=1) > local
    )
    return dict(
        procedure=VERSION,
        smoke=row.ref,
        recurring=digest(recurring),
        image=recurring["releaseImage"],
        epoch=recurring["generation"],
        scope=recurring["scope"],
        desk=recurring["desk"],
        account=recurring["account"],
        asset=row.body["asset"],
        parent=native_id(row.protected["parent"]),
        target=legs["limit"],
        stop=legs["stop"],
        symbol="SPY",
        qty=1,
        originalTarget=terms["target"],
        originalStop=terms["stop"],
        floor=format(p, ".2f"),
        validFrom=max(local, datetime.combine(eligible_day, time(9, 30), ET)).isoformat(),
        validUntil=(sessions[eligible_day] - timedelta(minutes=1)).isoformat(),
        effect="ONE_PATCH_ORIGINAL_TARGET_ONLY_NO_OTHER_SELL",
        risk="Limit can remain unfilled. The unchanged stop can fill below this floor. "
        "A simultaneous stop fill, double fill or uncertain replacement blocks activation.",
    )


async def accept_pair(db, packet, displayed, now, uid):
    from app.services.pilot_pending import accept

    if (
        set(packet) != {"recurring", "exceptionalExit"}
        or digest(packet) != displayed
        or packet["exceptionalExit"]
        != await review(db, packet["recurring"], packet["exceptionalExit"]["floor"])
    ):
        raise ValueError("EXACT_TARGET_REVIEW_REQUIRED")
    ref = await accept(db, packet["recurring"], now, host_uid=uid)
    a = packet["exceptionalExit"]
    if ref != a["recurring"] or now >= stamp(a["validUntil"]):
        raise ValueError("STALE_TARGET_REVIEW")
    await db.execute(
        text("""insert into spy_reprice_consents(smoke,recurring,ref,body)
        values(:s,:c,:r,cast(:b as jsonb)) on conflict(smoke) do nothing"""),
        dict(s=a["smoke"], c=ref, r=digest(a), b=json.dumps(a)),
    )
    if await db.scalar(
        text("select ref from spy_reprice_consents where smoke=:s"), {"s": a["smoke"]}
    ) != digest(a):
        raise ValueError("TARGET_EXCEPTION_ALREADY_AUTHORIZED")
    return dict(pendingConsent=ref, exceptionalExit=digest(a), review=displayed)


def native_id(value):
    if str(UUID(value)) != value:
        raise ValueError("CANONICAL_NATIVE_ID_REQUIRED")
    return value


def price(value):
    p = D(value)
    if not p.is_finite() or p < 1 or p != p.quantize(D(".01")):
        raise ValueError("CENT_PRICE_REQUIRED")
    return p


def proposal(consent, witness, quote, clock, now):
    """All times are aware. The bid is not rounded up or substituted for a missing floor."""
    day = now.astimezone(ET).date()
    close = schedule(day, day).get(day)
    opening = datetime.combine(day, time(9, 30), ET)
    if (
        not close
        or clock["is_open"] is not True
        or not opening <= now < close - timedelta(minutes=1)
        or not stamp(consent["validFrom"]) <= now < stamp(consent["validUntil"])
        or stamp(clock["next_close"]) != close
        or not max(opening, now - timedelta(seconds=2)) <= stamp(clock["timestamp"]) <= now
        or not max(opening, now - timedelta(seconds=2)) <= stamp(quote["t"]) <= now
    ):
        return None
    obs = witness["observation"]
    if (
        consent["procedure"] != VERSION
        or consent["symbol"] != "SPY"
        or consent["qty"] != 1
        or not consent["account"].endswith("7e7f")
        or (witness["native"], witness["ref"], witness["desk"])
        != (consent["account"], consent["smoke"], consent["desk"])
        or len({native_id(consent[k]) for k in ("parent", "target", "stop")}) != 3
        or witness["client"] != "spy-" + consent["smoke"][:40]
        or obs.get("parent") != consent["parent"]
        or not now - timedelta(seconds=5) <= stamp(witness["start"]) <= stamp(witness["end"]) <= now
    ):
        raise ValueError("REPRICE_BINDING_OR_FRESHNESS_CHANGED")
    if obs["state"] == "FLAT":
        return None  # terminal reconciliation remains independent
    if (
        obs["state"] != "PROTECTED"
        or obs["owned"] != "1"
        or obs["bought"] != "1"
        or obs["cashTied"] is not True
        or obs["brokerStatus"] != "filled"
        or len(obs["executions"]) != 1
        or sorted(obs["checkedChildren"]) != sorted([consent["target"], consent["stop"]])
        or sorted(tuple(r) for r in obs["legs"])
        != sorted([(consent["target"], "limit", "new"), (consent["stop"], "stop", "held")])
        or witness["openIds"] != [consent["target"]]
    ):
        raise ValueError("REPRICE_ORIGINAL_PROTECTION_REQUIRED")
    direct = {r["id"]: r for r in witness["brokerOrders"]}
    if set(direct) != {consent["parent"], consent["stop"], consent["target"]}:
        raise ValueError("REPRICE_DIRECT_IDS_CHANGED")
    for oid, role, px, state in [
        (consent["target"], "limit", "limit_price", "new"),
        (consent["stop"], "stop", "stop_price", "held"),
    ]:
        r = direct[oid]
        if (
            r["type"] != role
            or r["side"] != "sell"
            or r["asset_id"] != consent["asset"]
            or r["symbol"] != "SPY"
            or D(r["qty"]) != 1
            or D(r["filled_qty"]) != 0
            or r["time_in_force"] != "gtc"
            or r["status"] != state
            or r.get("replaces")
            or r.get("replaced_by")
            or D(r[px]) != price(consent["originalTarget" if role == "limit" else "originalStop"])
        ):
            raise ValueError("REPRICE_ORIGINAL_LEG_CHANGED")
    bid, ask = price(quote["bp"]), D(quote["ap"])
    if (
        quote.get("c") != ["R"]
        or (quote.get("bx"), quote.get("ax")) != ("V", "V")
        or min(D(str(quote[k])) for k in ("as", "bs")) < 1
        or not ask.is_finite()
        or ask < bid
        or (ask - bid) / bid > D(".0015")
    ):
        raise ValueError("REPRICE_QUOTE_SPREAD_INVALID")
    if not (
        bid >= price(consent["floor"])
        and price(consent["originalStop"]) < bid < price(consent["originalTarget"])
    ):
        return None
    return {
        "order": consent["target"],
        "limit_price": format(bid, ".2f"),
        "client_order_id": "sr-" + digest(consent)[:40],
    }


def replacement_read(consent, claim, terms, parent, old, direct, book):
    """Authenticate one native hop. Preserve old/new evidence; never use an ACK as a fill."""
    cid = "spy-" + consent["smoke"][:40]
    if (
        claim["order"] != consent["target"]
        or claim["client_order_id"] != "sr-" + digest(consent)[:40]
        or not price(consent["originalStop"])
        < price(claim["limit_price"])
        < price(consent["originalTarget"])
        or price(claim["limit_price"]) < price(consent["floor"])
        or parent["id"] != consent["parent"]
        or parent["client_order_id"] != cid
        or parent["asset_id"] != consent["asset"]
        or parent["status"] != "filled"
        or book["native"] != consent["account"]
        or book["reconciled"] is not True
    ):
        raise ValueError("REPRICE_CLAIM_OR_PARENT_CHANGED")
    if (
        old["id"] != consent["target"]
        or old["side"] != "sell"
        or old["type"] != "limit"
        or old["symbol"] != "SPY"
        or old["asset_id"] != terms["asset"]
        or D(old["qty"]) != 1
        or old["time_in_force"] != "gtc"
        or old["extended_hours"] is not False
        or D(old["limit_price"]) != price(consent["originalTarget"])
        or old.get("replaces")
        or old.get("parent_order_id", parent["id"]) != parent["id"]
    ):
        raise ValueError("REPRICE_ORIGINAL_TARGET_CHANGED")
    kids = parent.get("legs") or []
    by_id = {r["id"]: r for r in direct}
    if (
        len(kids) != 2
        or len(direct) != 2
        or set(by_id) != {k["id"] for k in kids}
        or consent["stop"] not in by_id
    ):
        raise ValueError("REPRICE_LINKED_STOP_REQUIRED")
    fields = (
        "id",
        "asset_id",
        "symbol",
        "type",
        "side",
        "status",
        "qty",
        "filled_qty",
        "limit_price",
        "stop_price",
        "client_order_id",
        "time_in_force",
        "extended_hours",
        "replaces",
        "replaced_by",
    )
    for k in kids:
        if any(k.get(f) != by_id[k["id"]].get(f) for f in fields) or any(
            r.get("parent_order_id", parent["id"]) != parent["id"] or r.get("legs")
            for r in (k, by_id[k["id"]])
        ):
            raise ValueError("REPRICE_NESTED_DIRECT_CONFLICT")
    stop = by_id[consent["stop"]]
    if (
        stop.get("replaced_by")
        or stop.get("replaces")
        or stop["type"] != "stop"
        or D(stop["stop_price"]) != price(consent["originalStop"])
        or stop.get("limit_price") is not None
    ):
        raise ValueError("REPRICE_STOP_CHANGED")
    if not old.get("replaced_by"):
        if old["id"] not in by_id or any(old.get(f) != by_id[old["id"]].get(f) for f in fields):
            raise ValueError("REPRICE_ORIGINAL_OUTCOME_UNKNOWN")
        obs = observation(terms, cid, parent, book, direct)
        return obs, None  # original natural exit, rejection or still in flight
    successor = native_id(old["replaced_by"])
    new = by_id.get(successor)
    if (
        not new
        or successor in (consent["parent"], consent["stop"], consent["target"])
        or old["status"] != "replaced"
        or D(old["filled_qty"]) != 0
        or old.get("filled_at")
        or new.get("replaces") != old["id"]
        or new.get("replaced_by")
        or new["client_order_id"] != claim["client_order_id"]
        or new["type"] != "limit"
        or new["side"] != "sell"
        or D(new["limit_price"]) != price(claim["limit_price"])
        or new.get("stop_price") is not None
    ):
        raise ValueError("REPRICE_NATIVE_SUCCESSION_UNCORROBORATED")
    # The smoke classifier rejects *all* replaces. Remove only the one proven
    # back-link in temporary copies for its ordinary bracket/lot arithmetic.
    clean = [k | {"replaces": None} if k["id"] == successor else k for k in kids]
    clean_direct = [r | {"replaces": None} if r["id"] == successor else r for r in direct]
    obs = observation(
        terms | {"target": claim["limit_price"]}, cid, parent | {"legs": clean}, book, clean_direct
    )
    if obs["state"] not in ("PROTECTED", "FLAT"):
        raise ValueError("REPRICE_PROTECTION_OR_FILL_UNCERTAIN")
    if any(
        D(f["price"]) < price(claim["limit_price"])
        for f in book["activities"]
        if f.get("activity_type") == "FILL" and f.get("order_id") == successor
    ):
        raise ValueError("REPRICE_FILL_BELOW_LIMIT")
    if obs["state"] == "FLAT" and (
        book["orders"]
        or sorted(k["status"] for k in kids) not in (["canceled", "filled"], ["expired", "filled"])
        or len(obs["executions"]) != 2
    ):
        raise ValueError("REPRICE_TERMINAL_SELL_REQUIRED")
    return obs, dict(
        old=old["id"],
        new=successor,
        stop=stop["id"],
        client=new["client_order_id"],
        limit=claim["limit_price"],
        oldStatus=old["status"],
    )


async def binding(db, ref, native, image):
    """Verify both receipts. A pending recurring receipt alone authorizes no PATCH."""
    row = (
        await db.execute(
            text("""select a.body,c.body as recurring from spy_reprice_consents a
        join pilot_pending_consents c on c.ref=a.recurring join spy_smoke_approval s on s.ref=a.smoke
        join paper_validation_epochs e on e.scope=c.scope and e.generation=c.generation
        where a.ref=:r and c.native=:n and s.native=c.native and s.body->>'desk'=c.desk
        and c.body->>'releaseImage'=:img and a.body->>'image'=:img
        and a.body->>'account'=c.native and a.body->>'desk'=c.desk
        and a.body->'epoch'=to_jsonb(e.generation)
        and not exists(select from pilot_pending_revocations v where v.ref=c.ref)
        and not exists(select from standing_grants g where g.id=c.ref)"""),
            dict(r=ref, n=native, img=image),
        )
    ).one_or_none()
    if (
        not row
        or digest(row.body) != ref
        or digest(row.recurring) != row.body["recurring"]
        or row.recurring.get("ownerConsent") != "MAC_OWNER_AUTO_PAPER_V1"
        or row.recurring.get("riskEpochTerms", {}).get("accounting") != "RECONCILED_PAPER_LEDGER"
    ):
        raise ValueError("CURRENT_EXCEPTIONAL_EXIT_CONSENT_REQUIRED")
    return row.body


async def origin(db, smoke):
    row = (
        await db.execute(
            text("""select a.ref,a.body,t.cmd from spy_reprice_consents a
        join spy_reprice_claims t on t.consent=a.ref where a.smoke=:s
        and a.issuer='alt_paper_control' and t.issuer='alt_paper_executor'"""),
            {"s": smoke},
        )
    ).one_or_none()
    if row and (row.ref != digest(row.body) or row.cmd["client_order_id"] != "sr-" + row.ref[:40]):
        raise ValueError("REPRICE_RECEIPT_CHANGED")
    return row


async def observe_chain(db, smoke, terms, reader, parent, book, direct):
    """GET-only recovery. Follow the predecessor by its immutable native ID."""
    row = await origin(db, smoke)
    if not row:
        return observation(terms, "spy-" + smoke[:40], parent, book, direct)
    old = await reader.order(row.body["target"])
    obs, link = replacement_read(row.body, row.cmd, terms, parent, old, direct, book)
    if link:
        obs["targetReprice"] = link | {"consent": row.ref}
    return obs


def validate_terminal_origin(row, claim):
    link = row[-1]["targetReprice"]
    if (
        not claim
        or claim.ref != link["consent"]
        or claim.body["parent"] != row[-1]["parent"]
        or claim.body["smoke"] != row[0]
        or claim.body["asset"] != row[1]["asset"]
        or claim.body["account"] != row[1]["native"]
        or link["old"] != claim.body["target"]
        or link["stop"] != claim.body["stop"]
        or link["limit"] != claim.cmd["limit_price"]
        or link["client"] != claim.cmd["client_order_id"]
        or link["oldStatus"] != "replaced"
        or native_id(link["new"]) in [link["old"], link["stop"], row[-1]["parent"]]
    ):
        raise ValueError("REPRICE_RECEIPT_CHANGED")


async def once(sessions, ref, native, image, observe, replace, now):
    """Only the commit winner reaches the price-only transport. No retry after commit."""
    from app.services.standing_grant import pinned
    from app.services.standing_worker_identity import verify

    async with sessions() as db:
        await verify(db)
        b = await binding(db, ref, native, image)
        if await db.scalar(text("select 1 from spy_reprice_claims where consent=:r"), {"r": ref}):
            return "LOOKUP_ONLY"
    w, q, c = await observe(b)
    cmd = proposal(b, w, q, c, now())
    if cmd is None:
        return "NO_REPLACEMENT"
    async with sessions.begin() as db:
        await pinned(db, b["scope"], b["desk"], native, lock=True, pilot_epoch=b["epoch"])
        await db.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:k,0))"),
            dict(k="pv-submit:" + b["scope"]),
        )
        await binding(db, ref, native, image)
        won = await db.scalar(
            text("""insert into spy_reprice_claims(consent,cmd,evidence)
            values(:r,cast(:c as jsonb),:e) on conflict do nothing returning consent"""),
            dict(
                r=ref, c=json.dumps(cmd), e=digest(json.loads(json.dumps([w, q, c], default=str)))
            ),
        )
    if not won:
        return "LOOKUP_ONLY"
    # Same session fence as pause, held until the bounded request returns. A
    # crash after claim commit but before send consumes the attempt as UNKNOWN.
    async with sessions.begin() as db:
        await pinned(db, b["scope"], b["desk"], native, lock=True, pilot_epoch=b["epoch"])
        await db.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:k,0))"),
            dict(k="pv-submit:" + b["scope"]),
        )
        await binding(db, ref, native, image)
        w, q, c = await observe(b)
        if proposal(b, w, q, c, now()) != cmd:
            return "CONSUMED_PREFLIGHT_CHANGED"
        await replace(
            cmd["order"],
            {"limit_price": cmd["limit_price"], "client_order_id": cmd["client_order_id"]},
        )
    return "LOOKUP_ONLY"
