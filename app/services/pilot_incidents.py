"""AR-002/004. Fresh GET-only witness; no acknowledgement or execution authority."""

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text

from app.brokers import alpaca_paper as paper
from app.brokers.mechanical_reader import ReceiptReader
from app.research.decisions import digest
from app.services import auto_ranked_pilot as pilot
from app.services.validation_book import account_sample


async def witness(db, scope, desk, native):
    from app.services.spy_smoke import child_reads
    from app.services.spy_target_reprice import observe_chain

    ref, policy, entry = (
        await db.execute(
            text("""select a.ref,a.body,e.body
        from spy_smoke_approval a join spy_smoke_events e on e.ref=a.ref and e.event='ENTRY'
        where a.native=:n and a.body->>'scope'=:s and a.body->>'desk'=:d
        and a.issuer='alt_paper_control'"""),
            dict(s=scope, d=desk, n=native),
        )
    ).one()
    hold = await pilot.original_hold(db, scope, desk, native)
    if (
        not native.endswith("7e7f")
        or policy["native"] != native
        or digest(policy) != ref
        or entry["client"] != "spy-" + ref[:40]
        or hold["ticket"] != policy["original"]
        or hold["account"] != native
    ):
        raise ValueError("INCIDENT_ACCOUNT_OR_TICKET_CHANGED")
    terms = policy | {k: entry["terms"][k] for k in ("limit", "stop", "target", "cash", "quoteAt")}
    reader = ReceiptReader()
    start = datetime.now(UTC)
    try:
        paper.check_identity(await reader("/account"), native)
        if await reader.parent(hold["client"]) is not None:
            raise ValueError("HISTORICAL_AAPL_ORDER_IDENTIFIED")
        parent = await reader.parent(entry["client"])
        if not parent:
            raise ValueError("SPY_PARENT_NOT_CORROBORATED")
        children = await child_reads(reader, parent)
        book = await account_sample(native)
        obs = await observe_chain(db, ref, terms, reader, parent, book, children)
        from app.services.protected_commissioning import monitor_cash

        obs = await monitor_cash(
            db, scope, desk, native, book, reader, obs, lambda: datetime.now(UTC)
        )
        paper.check_identity(await reader("/account"), native)
    finally:
        await reader.close()
    end = datetime.now(UTC)
    if not start <= book["start"] <= book["at"] <= end <= start + timedelta(seconds=15):
        raise ValueError("BROKER_WITNESS_STALE")
    if obs.get("state") == "FLAT" and obs.get("cashTied") is False:
        from app.services.pilot_cost_ledger import reconcile
        from app.services.pilot_risk_epoch import TERMS

        original = await db.scalar(
            text("select baseline from standing_sleeves where native=:n"), {"n": native}
        )
        ledger = reconcile(
            original,
            book,
            [
                dict(
                    id=ref,
                    symbol="SPY",
                    orders=[parent["id"], *obs["checkedChildren"]],
                    gross=obs["gross"],
                    executions=obs["executions"],
                    bound=TERMS["commissioningReserveUsd"],
                )
            ],
        )
        obs["postedCashTie"] = ledger
    ids = sorted(x["id"] for x in children)
    external = sorted(
        (x["symbol"], x["side"], str(Decimal(x["qty"]).normalize()))
        for x in book["positions"]
        if x["symbol"] != "SPY"
    )
    if (
        book["native"] != native
        or not book["reconciled"]
        or not (obs.get("cashTied") or obs.get("postedCashTie"))
        or (not obs.get("partitionDigest") and external != [("AMZN", "long", "74")])
        or obs.get("state") not in ("PROTECTED", "FLAT")
        or len(ids) != 2
        or ids != obs["checkedChildren"]
        or (not obs.get("partitionDigest") and not set(book["openOrderIds"]) <= set(ids))
        or any(
            x.get("symbol") == "AAPL"
            and x["activity_type"] == "FILL"
            and paper.stamp(x["transaction_time"]) >= paper.stamp(hold["entryFrom"])
            for x in book["activities"]
        )
    ):
        raise ValueError("INCIDENT_BOOK_UNCORROBORATED")
    # Persist only the strategy-specific evidence, not credentials or account numbers.
    fields = (
        "id",
        "parent_order_id",
        "client_order_id",
        "asset_id",
        "symbol",
        "side",
        "type",
        "qty",
        "filled_qty",
        "filled_avg_price",
        "status",
        "time_in_force",
        "limit_price",
        "stop_price",
        "replaced_by",
        "replaces",
    )
    return dict(
        ref=ref,
        native=native,
        desk=desk,
        scope=scope,
        start=start.isoformat(),
        end=end.isoformat(),
        client=entry["client"],
        hold=hold,
        observation=obs,
        openIds=book["openOrderIds"],
        external=external,
        children=ids,
        brokerOrders=[{k: r.get(k) for k in fields} for r in [parent, *children]],
        fills=[
            {k: r[k] for k in ("id", "order_id", "side", "qty", "price", "transaction_time")}
            for r in book["activities"]
            if r["id"] in obs["executions"]
        ],
        activitiesDigest=digest(json.loads(json.dumps(book["activities"], default=str))),
    )


def incident_key(key, reason):
    return bool(re.fullmatch("INCIDENT:" + digest(reason) + r"(?::occ:[0-9a-f-]{36})?", key))


def matches(proof, ref, event, flat, native):
    body = proof["body"]
    w = body["witness"]
    obs = w["observation"]
    return (
        proof["proof"] == digest(body)
        and body["ref"] == w["ref"] == ref
        and body["event"] == event["event"]
        and incident_key(event["event"], event["body"]["reason"])
        and body["incident"] == event["body"]
        and body["occurred"] == event["at"].isoformat()
        and event["at"] < paper.stamp(w["start"]) <= paper.stamp(w["end"])
        and w["native"] == native
        and w["client"] == "spy-" + ref[:40]
        and obs["state"] in ("PROTECTED", "FLAT")
        and (
            obs["cashTied"] is True
            or obs.get("postedCashTie", {}).get("cashUsd") == obs.get("bookedCash")
            and obs.get("postedCashTie") is not None
        )
        and obs["parent"] == flat["parent"]
        and w["children"] == flat["checkedChildren"]
        and obs["executions"].items() <= flat["executions"].items()
    )


async def record(db, scope, desk, native, ref, event, occurred):
    """One explicitly identified past occurrence. Never auto-clear by reason."""
    from app.services.standing_grant import require_control_login

    await require_control_login(db)
    row = (
        (
            await db.execute(
                text("""select event,body,at from spy_smoke_events
        where ref=:r and event=:e and at=:t"""),
                dict(r=ref, e=event, t=occurred),
            )
        )
        .mappings()
        .one()
    )
    reason = row["body"].get("reason")
    if not incident_key(event, reason) or reason not in (
        "BROKER_BOOK_CHANGED",
        "PAPER_GET_UNVERIFIED",
        "ConnectTimeout",
        "HTTPException",
        "RemoteProtocolError",
    ):
        raise ValueError("INCIDENT_CAUSE_NOT_SUPPORTED")
    w = await witness(db, scope, desk, native)
    body = dict(
        ref=ref, event=event, incident=row["body"], occurred=row["at"].isoformat(), witness=w
    )
    if reason in ("HTTPException", "RemoteProtocolError"):
        # The exception lost its HTTP detail. Only reconcile *exposure*, after
        # independently proving the submission was already known before this
        # occurrence; never infer which original endpoint failed.
        prior = (
            await db.execute(
                text("""select event,body from spy_smoke_events
            where ref=:r and event like 'READ:%' and at<:t order by at desc limit 1"""),
                dict(r=ref, t=occurred),
            )
        ).one_or_none()
        if (
            not prior
            or prior.event != "READ:" + digest(prior.body)
            or prior.body.get("parent") != w["observation"]["parent"]
            or prior.body.get("brokerStatus") != "filled"
            or prior.body.get("owned") != "1"
            or not prior.body.get("executions")
            or not prior.body["executions"].items() <= w["observation"]["executions"].items()
        ):
            raise ValueError("HTTP_INCIDENT_PREEXISTING_FILL_REQUIRED")
        body["priorRead"] = prior.event
    proof = digest(body)
    if not matches(dict(body=body, proof=proof), ref, row, w["observation"], native):
        raise ValueError("INCIDENT_WITNESS_MISMATCH")
    await db.execute(
        text("""insert into pilot_incident_proofs(ref,event,proof,body)
        values(:r,:e,:p,cast(:b as jsonb)) on conflict(ref,event) do nothing"""),
        dict(r=ref, e=event, p=proof, b=json.dumps(body)),
    )
    return await db.scalar(
        text("select proof from pilot_incident_proofs where ref=:r and event=:e"),
        dict(r=ref, e=event),
    )
