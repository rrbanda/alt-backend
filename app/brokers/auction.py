"""Alpaca Paper native exit primitives for a committed managed-exit claim."""

from decimal import Decimal
from uuid import UUID

import httpx

from app.brokers import alpaca_paper as paper
from app.brokers import postfill
from app.config import settings


def close_payload(entry_terms, units, client_id, *, day=False):
    if (
        entry_terms["profile"] != postfill.PROFILE
        or entry_terms["mode"] != "PAPER"
        or entry_terms["role"] != "ENTRY"
        or type(units) is not int
        or not 0 < units <= Decimal(entry_terms["qty"])
        or not client_id.startswith("day-" if day else "cls-")
        or day != ("dayCandidate" in entry_terms)
        or len(client_id) > 48
    ):
        raise ValueError("Invalid managed closing order")
    return dict(
        symbol=entry_terms["symbol"],
        qty=str(units),
        side="sell",
        type="market",
        time_in_force="day" if day else "cls",
        order_class="simple",
        extended_hours=False,
        client_order_id=client_id,
    )


def fill_digest(terms, fills):
    """Detect even offsetting external transactions between review and write."""
    from app.research.decisions import digest

    return digest(sorted(digest(r) for r in fills if r["symbol"] == terms["symbol"]))


async def write(terms, claim, *, prewrite):
    """prewrite must freshly recheck the durable claim, current authority, session and cutoff.
    A DELETE response is never a confirmed cancellation. No redirects or retries.
    """
    postfill.enabled()
    await paper.identity(terms["account"])
    from datetime import UTC, datetime

    day = "dayCandidate" in terms
    if day != ("dayTerms" in claim):
        raise ValueError("Exit procedure mismatch")
    if day:
        parent = postfill.verify(terms, await postfill.lookup(terms))
        if parent["brokerId"] != claim["parentId"] or (
            claim["action"] != "CANCEL_OWN_PARENT"
            and parent["status"] not in {"filled", "expired", "canceled"}
        ):
            raise ValueError("DAY parent changed")
        if claim["action"] != "CANCEL_OWN_PARENT":
            for frozen in claim["stopEvidence"]:
                stop = postfill.verify(frozen["terms"], await postfill.lookup(frozen["terms"]))
                if any(stop[k] != frozen[k] for k in ("brokerId", "status", "filled")):
                    raise ValueError("DAY stop changed since review")
    if day and claim["action"] == "CANCEL_OWN_PARENT":
        if parent["status"] not in {"new", "partially_filled"}:
            raise ValueError("Entry no longer working")
        method, path, kw = "DELETE", "/v2/orders/" + str(UUID(parent["brokerId"])), {}
    elif claim["action"] == "CANCEL_STOP":
        stop = claim["stopTerms"]
        if stop["role"] != "STOP" or any(
            stop[k] != terms[k]
            for k in (
                "ticketId",
                "asset",
                "account",
                "deskAccount",
                "grantDigest",
                "owner",
                "symbol",
            )
        ):
            raise ValueError("Stop outside originating ticket")
        obs = postfill.verify(stop, await postfill.lookup(stop))
        if (
            obs["brokerId"] != claim["stopId"]
            or obs["status"] != "new"
            or Decimal(obs["filled"]) != 0
        ):
            raise ValueError("Stop no longer working under these terms")
        method, path, kw = "DELETE", "/v2/orders/" + str(UUID(obs["brokerId"])), {}
    elif claim["action"] == ("CLOSE_VERIFIED_REMAINDER" if day else "SUBMIT_CLS"):
        orders = await paper.read(
            "/orders", {"status": "open", "limit": 500, "nested": "false"}, shape=list
        )
        holdings = await paper.read("/positions", shape=list)
        position = [p for p in holdings if p["asset_id"] == terms["asset"]]
        if (
            len(orders) >= 500
            or any(r["asset_id"] == terms["asset"] for r in orders)
            or len(position) != 1
            or position[0]["side"] != "long"
            or Decimal(paper.amount(position[0]["qty"])) != claim["units"]
        ):
            raise ValueError("Remaining inventory or competing order changed")
        method, path, kw = (
            "POST",
            "/v2/orders",
            {"json": close_payload(terms, claim["units"], claim["id"], day=day)},
        )
    else:
        raise ValueError("Unsupported managed exit")
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=settings.ALPACA_READ_TIMEOUT_SECONDS
    ) as client:
        if day and claim["action"] == "CANCEL_STOP":
            orders = await paper.read(
                "/orders", {"status": "open", "limit": 500, "nested": "false"}, shape=list
            )
            positions = await paper.read("/positions", shape=list)
            owned = [p for p in positions if p["asset_id"] == terms["asset"]]
            if (
                len(orders) >= 500
                or sorted(o["id"] for o in orders if o["asset_id"] == terms["asset"])
                != claim["openSells"]
                or len(owned) != 1
                or owned[0]["side"] != "long"
                or Decimal(paper.amount(owned[0]["qty"])) != Decimal(claim["owned"])
            ):
                raise ValueError("DAY inventory changed before canceling protection")
        if day and claim["action"] != "CANCEL_OWN_PARENT":
            fills = await paper.read(
                "/account/activities/FILL",
                {"page_size": settings.ALPACA_FILL_PAGE_SIZE, "direction": "desc"},
                shape=list,
            )
            if fill_digest(terms, fills) != claim["fillEvidence"]:
                raise ValueError("DAY fill evidence changed")
        clock = await paper.read("/clock")
        await prewrite()
        if (
            clock.get("is_open") is not True
            or paper.stamp(clock["next_close"]) != paper.stamp(claim["close"])
            or datetime.now(UTC) >= paper.stamp(claim["close"])
            or abs((datetime.now(UTC) - paper.stamp(clock["timestamp"])).total_seconds()) > 5
        ):
            raise ValueError("Regular session not confirmed")
        r = await client.request(
            method,
            paper.PAPER + path,
            **kw,
            headers={
                "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
                "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
            },
        )
        r.raise_for_status()


def verify_close(terms, cmd, row):
    wire = close_payload(
        terms, cmd["units"], cmd["id"], day=cmd["action"] == "CLOSE_VERIFIED_REMAINDER"
    )
    if (
        row.get("legs")
        or row.get("order_class") not in {"", "simple"}
        or row.get("asset_id") != terms["asset"]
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
        or Decimal(paper.amount(row.get("qty"))) != cmd["units"]
    ):
        raise ValueError("Closing auction identity mismatch")
    filled = Decimal(paper.amount(row["filled_qty"]))
    if filled > cmd["units"] or (row["status"] == "filled" and filled != cmd["units"]):
        raise ValueError("Invalid CLS quantity")
    return str(UUID(row["id"])), filled
