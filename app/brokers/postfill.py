"""Alpaca Paper transport for signed POST_FILL_GTC_V1; fixed host, no automatic POST retries."""

from decimal import Decimal as D

import httpx

from app.brokers import alpaca_paper as paper
from app.config import settings

PROFILE = "POST_FILL_GTC_V1"


def enabled():
    paper.configured()
    if (
        not settings.POSTFILL_PAPER_ENABLED
        or settings.BOT_MODE != "PAPER"
        or settings.PAPER_AUTO_APPROVE
    ):
        raise ValueError("Post-fill paper gateway disabled")


def payload(terms):
    """Native limit entry or stop exit, with no take-profit and no client-selected endpoint."""
    if terms["profile"] != PROFILE or terms["mode"] != "PAPER":
        raise ValueError("Profile mismatch")
    entry = terms["role"] == "ENTRY"
    if terms["role"] not in {"ENTRY", "STOP"}:
        raise ValueError("Unknown role")
    qty = D(terms["qty"])
    price = D(terms["price"])
    tick = D(".01") if price >= 1 else D(".0001")
    if (
        not qty.is_finite()
        or not price.is_finite()
        or qty <= 0
        or qty != int(qty)
        or price <= 0
        or price != price.quantize(tick)
    ):
        raise ValueError("Nonrepresentable order")
    return dict(
        symbol=terms["symbol"],
        qty=format(qty, "f"),
        type="limit" if entry else "stop",
        side="buy" if entry else "sell",
        time_in_force="day" if entry else "gtc",
        extended_hours=False,
        order_class="simple",
        client_order_id=terms["clientId"],
        **{"limit_price" if entry else "stop_price": format(price, "f")},
    )


async def send(terms, *, prewrite=None):
    enabled()
    if terms["role"] == "ENTRY":
        account = await paper.read("/account")
        paper.check_identity(account, terms["account"])
        if "paperFunding" in terms:
            from decimal import localcontext
            from app.services import paper_balance

            with localcontext() as ctx:
                ctx.prec = 90
                f = terms["paperFunding"]
                day = bool(terms.get("dayCandidate"))
                if (
                    f["basis"] != (paper_balance.DAY_POLICY if day else paper_balance.POLICY)
                    or (not day and D(terms["qty"]) != 1)
                    or (day and (f["account"] != terms["account"] or f["settlement"] != "UNKNOWN"))
                    or paper_balance.capacity(account, f["reserveUsd"])
                    < D(terms["qty"]) * D(terms["price"])
                    + D(terms["feeUsd"])
                    + (D(f["otherReservedUsd"]) if day else 0)
                ):
                    raise ValueError("Insufficient Alpaca paper balance after reserve and fees")
        if (
            account.get("status") != "ACTIVE"
            or account.get("currency") != "USD"
            or any(
                account.get(k) is not False
                for k in ("trading_blocked", "account_blocked", "trade_suspended_by_user")
            )
        ):
            raise ValueError("Paper account cannot open exposure")
        if prewrite is None:
            raise ValueError("Entry send requires a current dispatch claim")
        # Refuse queued next-day entries, unresolved outside ownership and stale
        # quotes, even if the earlier underwriting snapshot was acceptable.
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        clock = await paper.read("/clock")
        if (
            clock.get("is_open") is not True
            or abs((now - paper.stamp(clock["timestamp"])).total_seconds()) > 10
            or paper.stamp(clock["next_close"]) <= now + timedelta(seconds=10)
        ):
            raise ValueError("Fresh regular session required")
        positions = await paper.read("/positions", shape=list)
        # Validate the paper account's valuations before checking ownership.
        if positions:
            from app.services.paper_balance import check_concentration

            check_concentration(account, positions)
        orders = await paper.read(
            "/orders", {"status": "open", "limit": 500, "nested": "false"}, shape=list
        )
        if "unrelatedInventoryDigest" in terms:
            # Reconcile scoped test inventory even when broker funding is used.
            from app.services.shared_paper_book import inventory_digest

            if orders or any(p.get("side") != "long" for p in positions):
                raise ValueError("Shared account has open commitments or short inventory")
            actual = inventory_digest(
                ((p["asset_id"], p["qty"]) for p in positions), terms["asset"]
            )
            if actual != terms["unrelatedInventoryDigest"]:
                raise ValueError("Shared inventory changed before submission")
        if terms.get("dayCandidate") and terms.get("paperFunding"):
            expected = terms["paperFunding"]["inventory"]
            if (
                orders
                or len(positions) != len(expected)
                or {
                    p["asset_id"]: D(paper.amount(p["qty"]))
                    for p in positions
                    if p.get("side") == "long"
                }
                != {k: D(v) for k, v in expected.items()}
            ):
                raise ValueError("DAY broker commitments or inventory changed")
        if (
            (terms.get("dedicatedAccount") and (orders or positions))
            or len(orders) >= 500
            or any(r.get("asset_id") == terms["asset"] for r in positions + orders)
        ):
            raise ValueError("Exclusive instrument ownership required")
        asset = await paper.read("/assets/" + str(terms["asset"]))
        if (
            asset.get("id") != terms["asset"]
            or asset.get("class") != "us_equity"
            or asset.get("symbol") != terms["symbol"]
            or asset.get("status") != "active"
            or asset.get("tradable") is not True
        ):
            raise ValueError("Asset binding changed")
        policy = terms.get("quotePolicy")
        if policy not in {"IEX_REGULAR_V1", "SIP_REGULAR_V1"}:
            raise ValueError("Explicit execution quote policy required")
        basic = policy == "IEX_REGULAR_V1"
        q = await paper.read(
            f"/stocks/{terms['symbol']}/quotes/latest",
            {"feed": "iex" if basic else "sip"},
            market=True,
        )
        latest = q.get("quote") or {}
        now = datetime.now(UTC)
        if (
            q.get("symbol") != terms["symbol"]
            or latest.get("c") != ["R"]
            or min(D(paper.amount(latest.get(k))) for k in ("bs", "as")) <= 0
            or (basic and (latest.get("bx") != "V" or latest.get("ax") != "V"))
            or not D(terms["stopPrice"])
            < D(paper.amount(latest["bp"]))
            <= D(paper.amount(latest["ap"]))
            <= D(terms["price"])
            or not 0 <= (now - paper.stamp(latest["t"])).total_seconds() <= 10
            or now >= datetime.fromisoformat(terms["expiresAt"])
        ):
            raise ValueError("Entry evidence no longer eligible")
    else:
        await paper.identity(terms["account"])
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=settings.ALPACA_READ_TIMEOUT_SECONDS
    ) as client:
        if terms["role"] == "ENTRY":
            await prewrite()
            if datetime.now(UTC) >= datetime.fromisoformat(terms["expiresAt"]):
                raise ValueError("Entry expired before POST")
        r = await client.post(
            paper.PAPER + "/v2/orders",
            json=payload(terms),
            headers={
                "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
                "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
            },
        )
        r.raise_for_status()
        return r.json()


async def lookup(terms):
    await paper.identity(terms["account"])
    return await paper.read("/orders:by_client_order_id", {"client_order_id": terms["clientId"]})


def verify(terms, row):
    from uuid import UUID

    wire = payload(terms)
    if (
        not isinstance(row, dict)
        or row.get("asset_id") != terms["asset"]
        or row.get("legs")
        or row.get("order_class") not in {"", "simple"}
        or any(
            row.get(k) != wire[k]
            for k in (
                "symbol",
                "client_order_id",
                "side",
                "type",
                "time_in_force",
                "extended_hours",
            )
        )
    ):
        raise ValueError("Broker identity or order form mismatch")
    px = "limit_price" if terms["role"] == "ENTRY" else "stop_price"
    if D(paper.amount(row.get(px))) != D(wire[px]) or D(paper.amount(row.get("qty"))) != D(
        wire["qty"]
    ):
        raise ValueError("Broker terms mismatch")
    filled = D(paper.amount(row.get("filled_qty")))
    if filled > D(wire["qty"]):
        raise ValueError("Invalid fill quantity")
    status = row["status"]
    if (
        (status == "filled" and filled != D(wire["qty"]))
        or (status == "new" and filled != 0)
        or (status == "partially_filled" and not 0 < filled < D(wire["qty"]))
    ):
        raise ValueError("Inconsistent broker status")
    return dict(
        brokerId=str(UUID(row["id"])),
        status=status,
        filled=format(filled, "f"),
        observedAt=paper.stamp(row["updated_at"]).isoformat(),
    )
