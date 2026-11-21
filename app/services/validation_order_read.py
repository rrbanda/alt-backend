"""GET-only BT1 correlation. A found order is not proof of coverage or a final exit."""

import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.research.decisions import digest


async def lookup(native, client, *, read=paper.read):
    paper.check_identity(await read("/account"), native)
    first = await read("/orders:by_client_order_id", dict(client_order_id=client))
    oid = str(UUID(first["id"]))
    nested = await read("/orders/" + oid, dict(nested="true"))
    paper.check_identity(await read("/account"), native)
    if (
        first.get("client_order_id") != client
        or nested.get("client_order_id") != client
        or nested["id"] != oid
        or first["asset_id"] != nested["asset_id"]
    ):
        raise ValueError("ORDER_CORRELATION_MISMATCH")
    return nested


async def reconcile(db, desk, native, ident, *, read=paper.read):
    """Append positive observations only. Timeout/404/conflict never rearm or clear a claim."""
    from app.models.account import Account

    a = await db.get(Account, desk)
    if not a or a.scope != settings.gate_scope or a.broker_account_ref != native:
        raise ValueError("ORDER_ACCOUNT_MISMATCH")
    paper.assert_binding(a)
    t = (
        (
            await db.execute(
                text("""select t.* from paper_validation_tickets t
        join paper_validation_gates g using(scope,desk) where id=:id and g.native=:n
        and g.scope=:s and g.desk=:d and t.client_id is not null"""),
                dict(id=ident, n=native, s=a.scope, d=desk),
            )
        )
        .mappings()
        .one()
    )
    if digest(t["terms"]) != ident or t["client_id"] != "pv-" + ident[:40]:
        raise ValueError("TICKET_CORRELATION_MISMATCH")
    o = await lookup(native, t["client_id"], read=read)
    b = t["terms"]["order"]
    from decimal import Decimal as D

    if (
        o["asset_id"] != b["asset"]
        or o["symbol"] != b["symbol"]
        or o["side"] != "buy"
        or o["type"] != "limit"
        or o["order_class"] != "bracket"
        or o["time_in_force"] != "gtc"
        or o["extended_hours"] is not False
        or D(o["qty"]) != b["qty"]
        or D(o["limit_price"]) != D(b["limit"])
    ):
        raise ValueError("NATIVE_TERMS_CHANGED")
    body = dict(
        observedAt=datetime.now(UTC).isoformat(),
        parent=o["id"],
        client=t["client_id"],
        state=o["status"],
        filled=o["filled_qty"],
        children=[x["id"] for x in o.get("legs") or []],
    )
    await db.execute(
        text("""insert into paper_validation_order_reads(ticket,evidence,body)
        values(:id,:ref,cast(:b as jsonb)) on conflict do nothing"""),
        dict(id=ident, ref=digest(body), b=json.dumps(body)),
    )
    return body
