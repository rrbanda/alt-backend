"""Synthetic native observations for the portfolio replay. No transport or broker client."""

from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from app.research import alt_mom as strategy
from app.services.momentum_lifecycle import next_step

PROFILE = "SYNTHETIC_NATIVE_BRACKET_V1"


class Bracket:
    def __init__(self, row, quote, now, session15, log):
        self.plan = dict(
            scope="SYNTHETIC",
            account="simulator",
            id=row["signalId"],
            asset=row["assetId"],
            symbol=row["ticker"],
            units=row["units"],
            groupMode="NATIVE_BRACKET_V1",
            limit=row["limitUsd"],
            stop=row["stopUsd"],
            target=row["targetUsd"],
            approvedFrom=now,
            expires=now + timedelta(days=40),
            entryAt=now,
            entryDeadline=quote.validUntil,
            cancelAt=datetime.fromisoformat(row["cancelAt"]),
            session15=session15,
        )
        self.quote = quote
        self.log = log
        self.claims = {}
        self.orders = {}
        self.fills = []
        self.owned = 0
        self.parent = self.target = self.stop = self.close = None
        self.group = None

    def book(self, at, earnings=False):
        d = at.astimezone(strategy.ET).date()
        working = [
            r["id"]
            for r in (self.parent, self.target, self.stop, self.close)
            if r and r["status"] in {"new", "partially_filled"}
        ]
        return dict(
            sessionClose=strategy.schedule(d, d)[d],
            clockAt=at,
            isOpen=True,
            earningsDue=earnings,
            quoteUntil=self.quote.validUntil,
            bid=self.quote.bid,
            ask=self.quote.ask,
            owned=self.owned,
            orders=self.orders,
            activities=self.fills,
            workingIds=working,
        )

    def decide(self, at, earnings=False):
        return next_step(self.plan, self.book(at, earnings), self.claims, at)

    def protection_orders(self):
        """Snapshot actual modeled sell orders, not one supposed pair per buy fill."""
        rows = list(self.parent["legs"])
        if self.group and self.group["id"] in self.orders:
            rows.extend([self.target, self.stop])
        return [
            dict(
                id=row["id"],
                role=row["type"],
                qty=int(row["qty"]),
                filled=int(row["filled_qty"]),
                state=row["status"],
                active=row["status"] in {"new", "partially_filled"},
            )
            for row in rows
        ]

    def claim(self, at, kind, earnings=False):
        state, cmd = self.decide(at, earnings)
        if state != kind or not cmd:
            raise ValueError(f"MODELED_BRACKET_EXPECTED_{kind}_GOT_{state}")
        self.claims[cmd["id"]] = cmd
        self.log(at, self.plan["asset"], "MODELED_CLAIM", command=cmd, signalId=self.plan["id"])
        return cmd

    def order(self, key, typ, side, qty, status, **more):
        return (
            dict(
                id=str(uuid5(NAMESPACE_URL, f"{self.plan['id']}/{key}")),
                asset_id=self.plan["asset"],
                symbol=self.plan["symbol"],
                type=typ,
                side=side,
                qty=str(qty),
                status=status,
                filled_qty="0",
                time_in_force="gtc",
                extended_hours=False,
            )
            | more
        )

    def enter(self, at, lost_ack=False):
        c = self.claim(at, "ENTRY")
        n = c["qty"]
        self.target = self.order("tp", "limit", "sell", n, "held", limit_price=self.plan["target"])
        self.stop = self.order("sl", "stop", "sell", n, "held", stop_price=self.plan["stop"])
        self.parent = self.orders[c["id"]] = self.order(
            "parent",
            "limit",
            "buy",
            n,
            "new",
            limit_price=c["limit"],
            client_order_id=c["id"],
            order_class="bracket",
            legs=[self.target, self.stop],
        )
        if lost_ack:
            # No ACK or transport retry. Retain the independent modeled lookup
            # so a new reader can reconcile using just the persisted claim.
            from copy import deepcopy

            book = deepcopy(self.book(at))
            book.update(
                sessionClose=book["sessionClose"].isoformat(),
                clockAt=at.isoformat(),
                bid=str(book["bid"]),
                ask=str(book["ask"]),
                quoteUntil=book["quoteUntil"].isoformat(),
            )
            plan = {
                k: v.isoformat() if hasattr(v, "isoformat") else v for k, v in self.plan.items()
            }
            self.log(
                at, self.plan["asset"], "MODELED_ACK_LOST", clientId=c["id"], lookup=book, plan=plan
            )
            if self.decide(at) != ("ENTRY_WORKING", None):
                raise ValueError("MODELED_ACK_RECOVERY_UNKNOWN")

    def fill(self, row, at, n, price):
        done = int(row["filled_qty"]) + n
        row.update(
            filled_qty=str(done), status="filled" if done == int(row["qty"]) else "partially_filled"
        )
        self.fills.append(
            dict(
                id=f"{row['id']}:{done}",
                order_id=row["id"],
                activity_type="FILL",
                side=row["side"],
                symbol=row["symbol"],
                qty=str(n),
                price=str(price),
                transaction_time=at.isoformat(),
            )
        )
        self.owned += n if row["side"] == "buy" else -n

    def buy(self, at, n, price):
        self.fill(self.parent, at, n, price)
        state, _ = self.decide(at)
        self.log(at, self.plan["asset"], state, owned=self.owned, protectedQty=0)

    def cancel_parent(self, at):
        self.claim(at, "CANCEL_PARENT")

    def terminal_parent(self, at):
        self.parent["status"] = self.target["status"] = self.stop["status"] = "canceled"
        if self.owned:
            self.group = self.claim(at, "OCO")

    def activate(self, at):
        if self.group:
            c = self.group
            self.stop = self.order(
                "recovery-sl", "stop", "sell", self.owned, "new", stop_price=self.plan["stop"]
            )
            self.target = self.orders[c["id"]] = self.order(
                "recovery-tp",
                "limit",
                "sell",
                self.owned,
                "new",
                limit_price=self.plan["target"],
                client_order_id=c["id"],
                order_class="oco",
                legs=[self.stop],
            )
        else:
            self.target["status"] = self.stop["status"] = "new"
        if self.decide(at)[0] != "PROTECTED":
            raise ValueError("MODELED_BRACKET_COVERAGE_UNKNOWN")

    def cancel_group(self, at, earnings):
        self.claim(at, "CANCEL_GROUP", earnings)

    def liquidate(self, at, earnings):
        self.target["status"] = self.stop["status"] = "canceled"
        c = self.claim(at, "CLOSE", earnings)
        self.close = self.orders[c["id"]] = self.order(
            "close",
            "market",
            "sell",
            c["qty"],
            "new",
            time_in_force="day",
            client_order_id=c["id"],
        )

    def sell(self, at, n, price, reason):
        row = {"STOP": self.stop, "TARGET": self.target}.get(reason, self.close)
        self.fill(row, at, n, price)
        if reason in {"STOP", "TARGET"}:
            sibling = self.target if reason == "STOP" else self.stop
            if self.owned:
                sibling["qty"] = str(int(sibling["filled_qty"]) + self.owned)
            else:
                sibling["status"] = "canceled"
        state, _ = self.decide(at)
        if not self.owned and state != "CLOSED":
            raise ValueError("MODELED_BRACKET_NOT_CLOSED")
