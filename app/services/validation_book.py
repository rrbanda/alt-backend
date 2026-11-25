"""Trusted broker observations for a one-ticket commissioning run (BT1/BT3)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID

from sqlalchemy import text

from app.brokers import alpaca_paper as p
from app.services.momentum_risk import flows_and_inventory, position_marks
from app.services.paper_balance import capacity
from scripts.paper_funding_history import activities


class _ValuationMoved(ValueError):
    def __init__(self, identity):
        super().__init__("BROKER_VALUATION_MOVED")
        self.identity = identity


def _economic_identity(a, positions, orders, activities):
    # Mark-dependent fields may move with quotes. A new attempt still must
    # independently pass *all* checks, and keep the same ownership and cash.
    return (
        a["cash"],
        sorted(
            tuple(row[k] for k in ("asset_id", "symbol", "side", "qty", "cost_basis"))
            for row in positions
        ),
        sorted(orders, key=lambda row: row["id"]),
        sorted(activities, key=lambda row: row["id"]),
    )


async def account_sample(native, *, read=None, clock=lambda: datetime.now(UTC)):
    if read is not None and read is not p.read:
        return await _sample(native, read, clock)
    from fastapi import HTTPException

    prior = None
    began = clock()
    for attempt in range(3):
        session = p.BookReader()
        try:
            result = await _sample(native, session, clock, prior)
            if not began <= clock() <= began + timedelta(seconds=5):
                raise ValueError("BROKER_SNAPSHOT_TIMEOUT")
            return result
        except _ValuationMoved as exc:
            if attempt == 2 or clock() >= began + timedelta(seconds=5):
                raise
            prior = exc.identity
        except HTTPException as exc:
            if attempt or exc.detail != {"error": "ALPACA_READ_TRANSPORT_UNAVAILABLE"}:
                raise
        finally:
            session.close()


async def _sample(native, read, clock, prior=None):
    start = clock()
    first = await read("/account")
    p.check_identity(first, native)
    cfg = await read("/account/configurations")
    positions = await read("/positions", shape=list)
    orders = await read("/orders", dict(status="open", nested="false", limit=500), shape=list)
    rows, _ = await activities(read, clock())
    a = await read("/account")
    p.check_identity(a, native)
    now = clock()
    if len(orders) >= 500:
        raise ValueError("BROKER_OPEN_ORDER_LIST_INCOMPLETE")
    if cfg["suspend_trade"] is not False:
        raise ValueError("BROKER_TRADING_SUSPENDED")
    if a["cash"] != first["cash"]:
        raise ValueError("BROKER_CASH_CHANGED")
    if not start <= now <= start + timedelta(seconds=5):
        raise ValueError("BROKER_SNAPSHOT_TIMEOUT")
    _, net, cash = flows_and_inventory(rows)
    if D(a["cash"]) != cash or cash < 0:
        raise ValueError("CASH_NOT_RECONCILED")
    available = capacity(a, D(0))
    moved = any(a[k] != first[k] for k in ("equity", "buying_power"))
    if moved or prior is not None:
        identity = _economic_identity(a, positions, orders, rows)
        if prior is not None and identity != prior:
            raise ValueError("BROKER_ECONOMIC_BOOK_CHANGED")
        if moved:
            raise _ValuationMoved(identity)
    # The prior attempt was discarded, not revalued. Only a fresh stable
    # attempt may reach the independent position/ledger/equity tie-out.
    obs = dict(native=native, start=start, end=now, account=a, positions=positions, orders=orders)
    marks, gross, _ = position_marks(obs, net, {}, now)
    if gross > D(a["equity"]):
        raise ValueError("LEVERAGED_ACCOUNT")
    return dict(
        native=native,
        at=now,
        start=start,
        reconciled=True,
        availableCash=str(available),
        accountEquity=a["equity"],
        bookedCash=str(cash),
        buyingPower=a["buying_power"],
        externalAssets=sorted(r["asset_id"] for r in positions),
        holdings=marks,
        openOrderIds=sorted(r["id"] for r in orders),
        orders=orders,
        activities=rows,
        positions=positions,
    )


async def no_competing_reservations(db, desk, native):
    # Account may be registered under several desk scopes. Reservations on *any*
    # mapping are relevant. An unknown pending position consumes the entire slot.
    busy = await db.scalar(
        text("""select exists(
        select 1 from reservations r join accounts a on a.id=r.account_id
          where a.broker_account_ref=:n and r.status='ACTIVE'
        union all select 1 from external_action_slots where native=:n
        union all select 1 from momentum_run_positions p join accounts a on a.id=p.account_id
          where a.broker_account_ref=:n and p.state not in ('CLOSED','ENTRY_SKIPPED')
        union all select 1 from paper_validation_tickets t join accounts a on a.id=t.desk
          where a.broker_account_ref=:n and t.desk<>:d and not t.revoked)"""),
        dict(n=native, d=desk),
    )
    if busy:
        raise ValueError("COMPETING_RESERVATION")


async def first_entry_book(
    db,
    desk,
    native,
    ident,
    order,
    baseline,
    *,
    stream,
    read=p.read,
    clock=lambda: datetime.now(UTC),
):
    generation = stream.generation
    if not stream.connected or stream.native != native:
        raise ValueError("STREAM_DISCONNECTED")
    await no_competing_reservations(db, desk, native)
    used = await db.scalar(
        text("""select count(*) from paper_validation_tickets where desk=:d
        and id<>:i and (client_id is not null or (not revoked and expires>now()))"""),
        dict(d=desk, i=ident),
    )
    if used:
        raise ValueError("FIRST_PROBE_SLOT_OCCUPIED")
    snap = await account_sample(native, read=read, clock=clock)
    if (
        snap["openOrderIds"]
        or snap["externalAssets"] != baseline["externalAssets"]
        or order["asset"] in snap["externalAssets"]
        or order["symbol"] == "AMZN"
    ):
        raise ValueError("FIRST_PROBE_BOOK_CHANGED")
    asset = await read("/assets/" + str(UUID(order["asset"])))
    if (
        asset["id"] != order["asset"]
        or asset["symbol"] != order["symbol"]
        or asset["class"] != "us_equity"
        or not asset["tradable"]
        or asset["status"] != "active"
    ):
        raise ValueError("ASSET_CHANGED")
    broker = await read("/clock")
    q = await read("/stocks/" + order["symbol"] + "/quotes/latest", dict(feed="iex"), market=True)
    quote = q["quote"]
    now = clock()
    from datetime import time

    from app.research.alt_mom import ET, schedule

    local = now.astimezone(ET)
    day = local.date()
    from app.research import entry_timing as timing

    opening = timing.start(now, order)
    timing.check_open(order, now, p.stamp(broker["timestamp"]), p.stamp(quote["t"]))
    cutoff = datetime.combine(day, time(10, 0), ET)
    if (
        day not in schedule(day, day)
        or not opening <= now < cutoff
        or p.stamp(order["validFrom"]) != opening
        or p.stamp(order["cancelAt"]) != cutoff
    ):
        raise ValueError("PROBE_SESSION_CHANGED")
    if (
        not broker["is_open"]
        or not timedelta(0) <= now - p.stamp(broker["timestamp"]) <= timedelta(seconds=5)
        or q["symbol"] != order["symbol"]
        or quote.get("c") != ["R"]
        or quote.get("ax") != "V"
        or quote.get("bx") != "V"
        or min(D(str(quote[k])) for k in ("bs", "as")) < 1
        or generation != stream.generation
        or not p.stamp(order["validFrom"]) <= now < p.stamp(order["cancelAt"])
        or now - snap["start"] > timedelta(seconds=5)
    ):
        raise ValueError("PROBE_MARKET_UNAVAILABLE")
    return dict(
        native=native,
        at=snap["start"],
        quoteAt=p.stamp(quote["t"]),
        isOpen=True,
        reconciled=True,
        protected=True,
        streamHealthy=True,
        streamGeneration=generation,
        lossPaused=False,
        bid=str(quote["bp"]),
        ask=str(quote["ap"]),
        occupiedAssets=snap["externalAssets"],
        freeAccountCash=snap["availableCash"],
        freeSleeveCash=baseline["allocation"],
        sleeveEquity=baseline["allocation"],
        sectorUsed="0",
        openAndReservedRisk="0",
        slots=0,
    )
