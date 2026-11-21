"""AR-002. Paper-only external holding observations and exact SELL wires."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID

import httpx

from app.brokers import alpaca_paper as p
from app.brokers import postfill
from app.config import settings
from app.research.decisions import digest
from app.services.fill_evidence import observed_fills
from app.services.momentum_risk import flows_and_inventory
from scripts.paper_funding_history import activities

PROFILE = "EXACT_EXTERNAL_LONG_PAPER_V1"
KINDS = {"STOP", "OCO", "REDUCE", "CLOSE"}
TERMINAL = {"filled", "canceled", "expired", "rejected"}
# Independent E04 review identifies the exact scope/native account/order form.
# No deployment or command-line option can supply a release.
RELEASES: dict[tuple[str, str, str, str], datetime] = {}


def wire(t):
    if (
        set(t)
        != {
            "profile",
            "mode",
            "scope",
            "owner",
            "keyId",
            "desk",
            "native",
            "asset",
            "symbol",
            "nonce",
            "kind",
            "units",
            "holding",
            "stop",
            "limit",
            "inventoryDigest",
            "validFrom",
            "expiresAt",
        }
        or t["profile"] != PROFILE
        or t["mode"] != "PAPER"
    ):
        raise ValueError("EXTERNAL_MANIFEST_INVALID")
    for k in ("nonce", "asset", "native"):
        if str(UUID(t[k])) != t[k]:
            raise ValueError("INVALID_NATIVE_REFERENCE")
    if (
        not all(isinstance(t[k], str) and t[k].strip() for k in ("scope", "owner", "keyId", "desk"))
        or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", t["symbol"])
        or not re.fullmatch(r"[0-9a-f]{64}", t["inventoryDigest"])
        or p.stamp(t["validFrom"]) >= p.stamp(t["expiresAt"])
    ):
        raise ValueError("INVALID_EXTERNAL_BINDING")
    kind, qty, holding = t["kind"], t["units"], t["holding"]
    if (
        kind not in KINDS
        or type(qty) is not int
        or type(holding) is not int
        or not 0 < qty <= holding
        or (kind == "REDUCE") != (qty < holding)
    ):
        raise ValueError("EXACT_WHOLE_LONG_REQUIRED")
    for key, required in (("stop", kind in {"STOP", "OCO"}), ("limit", kind != "STOP")):
        val = t[key]
        if val is None and not required:
            continue
        if (
            not required
            or not isinstance(val, str)
            or not re.fullmatch(r"\d{1,16}(\.\d{1,4})?", val)
        ):
            raise ValueError("EXACT_PRICE_REQUIRED")
        price = D(val)
        if price <= 0 or price % (D(".01") if price >= 1 else D(".0001")):
            raise ValueError("INVALID_PRICE_TICK")
    if kind == "OCO" and D(t["stop"]) >= D(t["limit"]):
        raise ValueError("INVALID_OCO_RANGE")
    w = dict(
        symbol=t["symbol"],
        qty=str(qty),
        side="sell",
        extended_hours=False,
        type="stop" if kind == "STOP" else "limit",
        time_in_force="gtc" if kind in {"STOP", "OCO"} else "day",
        order_class="oco" if kind == "OCO" else "simple",
        client_order_id="ext-" + digest(t)[:44],
    )
    if kind == "OCO":
        w.update(take_profit={"limit_price": t["limit"]}, stop_loss={"stop_price": t["stop"]})
    else:
        w["stop_price" if kind == "STOP" else "limit_price"] = t[
            "stop" if kind == "STOP" else "limit"
        ]
    return w


def released(t, now):
    until = RELEASES.get((PROFILE, t["scope"], t["native"], t["kind"]))
    if not until or now >= until:
        raise ValueError("EXTERNAL_PROCEDURE_NOT_RELEASED")


def inventory_digest(rows, exclude=()):
    # Inception fills, not just a balance. Same-size external round trips and
    # corrections invalidate the approval even when net units do not change.
    return digest(
        sorted(
            digest({k: str(v) for k, v in r.items()}) for r in rows if r["order_id"] not in exclude
        )
    )


async def sample(t, *, lookup=False, read=p.read, clock=lambda: datetime.now(UTC)):
    start = clock()
    account = await read("/account")
    p.check_identity(account, t["native"])
    a = await read("/assets/" + str(UUID(t["asset"])))
    if (a["id"], a["symbol"], a["class"], a["tradable"], a["status"]) != (
        t["asset"],
        t["symbol"],
        "us_equity",
        True,
        "active",
    ):
        raise ValueError("EXTERNAL_ASSET_CHANGED")
    mkt = await read("/clock")
    rows, _ = await activities(read, clock())
    _, net, cash = flows_and_inventory(rows)
    positions = await read("/positions", shape=list)
    if (
        any(r["side"] != "long" for r in positions)
        or len({r["symbol"] for r in positions}) != len(positions)
        or {r["symbol"]: D(p.amount(r["qty"])) for r in positions} != net
    ):
        raise ValueError("EXTERNAL_INVENTORY_UNKNOWN")

    def scoped(row):
        match = row["asset_id"] == t["asset"]
        if match != (row["symbol"] == t["symbol"]):
            raise ValueError("EXTERNAL_ASSET_ALIAS")
        return match

    held = [r for r in positions if scoped(r)]
    row = held[0] if held else None
    qty = D(p.amount(row["qty"])) if row else D(0)
    mark = D(p.amount(row["current_price"])) if row else D(0)
    cost = D(p.amount(row["avg_entry_price"])) if row else D(0)
    if (
        qty != int(qty)
        or row
        and (
            min(mark, cost, qty) <= 0
            or abs(mark * qty - D(p.amount(row["market_value"]))) > D(".005")
        )
    ):
        raise ValueError("EXTERNAL_VALUATION_UNKNOWN")
    found = None
    if lookup:
        cid = wire(t)["client_order_id"]
        head = await read("/orders:by_client_order_id", {"client_order_id": cid})
        found = await read("/orders/" + str(UUID(head["id"])), {"nested": "true"})
        if (
            found["id"] != head["id"]
            or head["client_order_id"] != cid
            or found["client_order_id"] != cid
        ):
            raise ValueError("EXTERNAL_LOOKUP_CONFLICT")
    flat = await read("/orders", dict(status="open", nested="false", limit=500), shape=list)
    nested = await read("/orders", dict(status="open", nested="true", limit=500), shape=list)
    if max(len(flat), len(nested)) >= 500:
        raise ValueError("EXTERNAL_ORDER_COVERAGE_UNKNOWN")
    open_rows = [r for r in flat if scoped(r)]
    nested_ids = set()

    def walk(r):
        if scoped(r):
            nested_ids.add(r["id"])
        for child in r.get("legs") or []:
            walk(child)

    for root in nested:
        walk(root)
    if len({r["id"] for r in open_rows}) != len(open_rows) or nested_ids != {
        r["id"] for r in open_rows
    }:
        raise ValueError("EXTERNAL_ORDER_COVERAGE_UNKNOWN")
    if row:
        quote = await read(f"/stocks/{t['symbol']}/quotes/latest", {"feed": "iex"}, market=True)
        q = quote["quote"]
        bid, ask = D(p.amount(q["bp"])), D(p.amount(q["ap"]))
        if (
            quote["symbol"] != t["symbol"]
            or q.get("c") != ["R"]
            or (q.get("bx"), q.get("ax")) != ("V", "V")
            or not 0 < bid <= mark <= ask
            or min(D(p.amount(q[k])) for k in ("bs", "as")) <= 0
            or not start - timedelta(seconds=10) <= p.stamp(q["t"]) <= clock()
        ):
            raise ValueError("EXTERNAL_QUOTE_UNKNOWN")
    final = await read("/account")
    p.check_identity(final, t["native"])
    end = clock()
    if (
        not end - timedelta(seconds=10) <= start <= end
        or final["currency"] != "USD"
        or final["status"] != "ACTIVE"
        or any(
            final[k] is not False
            for k in ("trading_blocked", "account_blocked", "trade_suspended_by_user")
        )
        or account["cash"] != final["cash"]
        or abs(cash - D(p.amount(final["cash"], signed=True))) > D(".005")
    ):
        raise ValueError("EXTERNAL_ACCOUNT_NOT_RECONCILED")
    gross = sum((D(p.amount(pos["market_value"])) for pos in positions), D(0))
    equity = D(p.amount(final["equity"]))
    if (
        equity <= 0
        or abs(cash + gross - equity) > D(".005")
        or any(
            abs(
                D(p.amount(pos["qty"])) * D(p.amount(pos["current_price"]))
                - D(p.amount(pos["market_value"]))
            )
            > D(".005")
            for pos in positions
        )
    ):
        raise ValueError("EXTERNAL_PORTFOLIO_VALUE_UNKNOWN")
    return dict(
        held=int(qty),
        mark=mark,
        cost=cost,
        order=found,
        open=open_rows,
        bid=bid if row else None,
        ask=ask if row else None,
        equity=equity,
        # Other open commitments require the portfolio risk worker's complete
        # order/ownership reconciliation; do not claim spare capacity here.
        otherRisk=sum(
            (D(p.amount(pos["market_value"])) for pos in positions if not scoped(pos)), D(0)
        )
        if len(flat) == len(open_rows) and all(scoped(r) for r in nested)
        else None,
        end=end,
        fills=[r for r in rows if r["activity_type"] == "FILL" and r["symbol"] == t["symbol"]],
        session=mkt["is_open"] is True
        and end - timedelta(seconds=10)
        <= p.stamp(mkt["timestamp"])
        <= end
        < p.stamp(mkt["next_close"]),
    )


def preflight(t, b, now):
    wire(t)
    if not (
        p.stamp(t["validFrom"]) <= now < p.stamp(t["expiresAt"])
        and now - timedelta(seconds=10) <= b["end"] <= now
        and b["session"]
    ):
        raise ValueError("EXTERNAL_AUTHORITY_OR_SESSION_STALE")
    if (
        b["open"]
        or b["held"] != t["holding"]
        or inventory_digest(b["fills"]) != t["inventoryDigest"]
    ):
        raise ValueError("EXTERNAL_POSITION_OR_ORDERS_CHANGED")
    if (
        t["stop"]
        and not D(t["stop"]) < b["bid"]
        or t["kind"] == "OCO"
        and not b["ask"] < D(t["limit"])
    ):
        raise ValueError("EXTERNAL_PROTECTION_PRICE_CHANGED")


async def send(t, prewrite):
    postfill.enabled()
    w = wire(t)
    await p.identity(t["native"])
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=settings.ALPACA_READ_TIMEOUT_SECONDS
    ) as client:
        await prewrite()
        released(t, datetime.now(UTC))
        if not p.stamp(t["validFrom"]) <= datetime.now(UTC) < p.stamp(t["expiresAt"]):
            raise ValueError("EXTERNAL_AUTHORITY_EXPIRED")
        res = await client.post(
            p.PAPER + "/v2/orders",
            json=w,
            headers={
                "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
                "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
            },
        )
        res.raise_for_status()
        ack = res.json()
        if ack["client_order_id"] != w["client_order_id"]:
            raise ValueError("EXTERNAL_ACK_MISMATCH")
        return str(UUID(ack["id"]))


def reconcile(t, b):
    """Never infer a sale from absence or protection from an ACK."""
    w, root = wire(t), b["order"]
    oco = t["kind"] == "OCO"
    children = root.get("legs") or []
    if (
        root["client_order_id"] != w["client_order_id"]
        or root["order_class"] not in ({"oco"} if oco else {"simple", ""})
        or len(children) != int(oco)
    ):
        raise ValueError("EXTERNAL_ORDER_FORM_CHANGED")
    legs = [root, *children]
    ids = [str(UUID(r["id"])) for r in legs]
    open_rows = {r["id"]: r for r in b["open"]}
    working = set()
    sold = 0
    executions = []
    execution_evidence = {}
    for i, r in enumerate(legs):
        typ = "stop" if i else w["type"]
        key = "stop_price" if typ == "stop" else "limit_price"
        qty, done = (D(p.amount(r[k])) for k in ("qty", "filled_qty"))
        status = r["status"]
        if (
            len(set(ids)) != len(legs)
            or r["symbol"] != t["symbol"]
            or r["asset_id"] != t["asset"]
            or r["side"] != "sell"
            or r["type"] != typ
            or r["extended_hours"] is not False
            or r["time_in_force"] != w["time_in_force"]
            or r.get("limit_price" if typ == "stop" else "stop_price") is not None
            or D(p.amount(r[key])) != D(t["stop" if typ == "stop" else "limit"])
            or qty != int(qty)
            or done != int(done)
            or not 0 <= done <= qty <= t["units"]
            or not oco
            and qty != t["units"]
            or status == "filled"
            and done != qty
            or status in {"new", "rejected"}
            and done
            or status == "partially_filled"
            and not 0 < done < qty
        ):
            raise ValueError("EXTERNAL_ORDER_TERMS_CHANGED")
        if done or any(f["order_id"] == r["id"] for f in b["fills"]):
            total, _, refs, gap = observed_fills(r, b["fills"])
            if gap or D(total) != done:
                raise ValueError("EXTERNAL_EXECUTION_UNKNOWN")
            executions.extend(refs)
            for fill in b["fills"]:
                if fill["order_id"] == r["id"]:
                    if not p.stamp(t["validFrom"]) <= p.stamp(fill["transaction_time"]) <= b["end"]:
                        raise ValueError("EXTERNAL_EXECUTION_TIME_CONFLICT")
                    if typ == "limit" and D(fill["price"]) < D(t["limit"]):
                        raise ValueError("EXTERNAL_EXECUTION_PRICE_CONFLICT")
                    execution_evidence[fill["id"]] = digest({k: str(v) for k, v in fill.items()})
        sold += int(done)
        if status in {"new", "partially_filled"}:
            working.add(r["id"])
            flat = open_rows.get(r["id"], {})
            if any(
                flat.get(k) != r.get(k)
                for k in (
                    "asset_id",
                    "symbol",
                    "type",
                    "side",
                    "status",
                    "qty",
                    "filled_qty",
                    "time_in_force",
                    "extended_hours",
                    "limit_price",
                    "stop_price",
                )
            ):
                raise ValueError("EXTERNAL_OPEN_ORDER_CONFLICT")
        elif status not in TERMINAL:
            raise ValueError("EXTERNAL_ORDER_STATE_UNKNOWN")
    if (
        working != open_rows.keys()
        or t["holding"] - sold != b["held"]
        or sold > t["units"]
        or len(set(executions)) != len(executions)
        or inventory_digest(b["fills"], ids) != t["inventoryDigest"]
        or any(
            D(r["qty"]) - D(r["filled_qty"]) != t["units"] - sold
            for r in legs
            if r["id"] in working
        )
    ):
        raise ValueError("EXTERNAL_OWNERSHIP_OR_COMMITMENTS_UNKNOWN")
    # Partial, elected, crossed, or incomplete protection gets no risk credit.
    protected = (
        b["held"]
        if (
            t["stop"]
            and working == set(ids)
            and not sold
            and all(r["status"] == "new" for r in legs)
            and D(t["stop"]) < b["mark"]
            and (not oco or b["mark"] < D(t["limit"]))
        )
        else 0
    )
    charge = (
        b["held"] * b["mark"]
        if not protected
        else protected * (max(b["cost"], b["mark"]) - D(t["stop"]))
    )
    budget = b["equity"] * D(".02")
    remaining = budget - charge - b["otherRisk"] if b["otherRisk"] is not None else None
    return dict(
        state="TERMINAL"
        if not working
        else "PROTECTED"
        if protected
        else "PARTIAL"
        if sold
        else "WORKING",
        statuses=[r["status"] for r in legs],
        ids=ids,
        executions=sorted(executions),
        executionEvidence=execution_evidence,
        observedAt=b["end"].isoformat(),
        sold=sold,
        held=b["held"],
        protected=protected,
        riskUsd=str(charge),
        unrealizedPnlUsd=str(b["held"] * (b["mark"] - b["cost"])),
        markToStopDownsideUsd=str(protected * (b["mark"] - D(t["stop"]))) if protected else None,
        entryToStopPnlUsd=str(protected * (D(t["stop"]) - b["cost"])) if protected else None,
        riskBudgetUsd=str(budget),
        remainingAggregateRiskUsd=str(remaining) if remaining is not None else None,
        fullRiskEntryUsd=str(b["equity"] * D(".005")),
        workingIds=sorted(working),
    )
