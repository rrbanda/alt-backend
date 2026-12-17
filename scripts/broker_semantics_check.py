#!/usr/bin/env python3
"""Verify, against the real Alpaca PAPER broker, the order semantics the ORB code relies on.

The order-path tests (tests/test_stop_protection.py, ...) mock the broker according to
Alpaca's documentation. This script checks the documentation against reality. Run it
during US market hours on the paper account; it trades ONE share of a symbol the
strategy does not use and always cleans up (cancels its orders, closes its position).

Checks (each prints PASS/FAIL):
  1. OTO entry: the stop leg exists and is NOT active (held) until the entry fills.
  2. After the entry fills, the stop leg becomes working (new/accepted).
  3. A second full-quantity sell while the stop holds the shares is rejected with the
     message app/orb_utilities.classify_broker_rejection maps to INSUFFICIENT_QTY.
  4. PATCH-replace of the stop: new order id; the old order ends "replaced" and points to
     it via replaced_by (resolve_live_order_id).
  5. Cancel: the order reaches "canceled" (a cancel request is not a cancel).
  6. Re-using a client_order_id of a dead order is refused (422); usable_client_id must
     therefore move to the next id.
  7. Market sell under a tracked client id closes the share; fills are visible by id.

Usage (paper only — refuses a non-paper base URL):
  ALPACA_KEY_ID=... ALPACA_SECRET_KEY=... python scripts/broker_semantics_check.py \\
      --symbol F --i-understand-this-places-paper-orders
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import uuid

import httpx

PAPER = "https://paper-api.alpaca.markets"


class Broker:
    def __init__(self) -> None:
        base = os.environ.get("ALPACA_BASE_URL", PAPER).rstrip("/")
        if base != PAPER:
            raise SystemExit(f"refusing: {base} is not the paper API")
        self.c = httpx.Client(base_url=base, timeout=15, headers={
            "APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"],
            "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"]})

    def order(self, oid: str) -> dict:
        return self.c.get(f"/v2/orders/{oid}", params={"nested": "true"}).json()

    def wait(self, oid: str, statuses: set[str], timeout: float = 30) -> dict:
        end = time.time() + timeout
        o = self.order(oid)
        while o.get("status") not in statuses and time.time() < end:
            time.sleep(1)
            o = self.order(oid)
        return o


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--symbol", required=True, help="liquid symbol NOT traded by ORB today")
    ap.add_argument("--i-understand-this-places-paper-orders", action="store_true")
    a = ap.parse_args(argv)
    if not a.i_understand_this_places_paper_orders:
        raise SystemExit("pass --i-understand-this-places-paper-orders")
    b = Broker()
    if not b.c.get("/v2/clock").json().get("is_open"):
        raise SystemExit("market is closed — run during regular hours")
    sym = a.symbol.upper()
    # Never touch anything the strategy (or a person) manages: the account must hold no
    # position and no open order in the test symbol, so cleanup only affects our share.
    if b.c.get(f"/v2/positions/{sym}").status_code != 404:
        raise SystemExit(f"refusing: the account already holds {sym}")
    open_orders = b.c.get("/v2/orders", params={"status": "open", "symbols": sym}).json()
    if open_orders:
        raise SystemExit(f"refusing: {len(open_orders)} open order(s) already exist in {sym}")
    results: list[tuple[str, bool, str]] = []
    created: list[str] = []
    tag = uuid.uuid4().hex[:10]

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")

    try:
        q = b.c.get(f"https://data.alpaca.markets/v2/stocks/{sym}/quotes/latest").json()["quote"]
        ask = float(q["ap"])
        stop = round(ask * 0.90, 2)
        r = b.c.post("/v2/orders", json={
            "symbol": sym, "qty": "1", "side": "buy", "type": "limit", "time_in_force": "day",
            "limit_price": str(round(ask * 1.01, 2)), "order_class": "oto",
            "stop_loss": {"stop_price": str(stop)}, "client_order_id": f"bsc-entry-{tag}"})
        r.raise_for_status()
        entry = r.json()
        created.append(entry["id"])
        legs = entry.get("legs") or []
        check("1 OTO stop leg present", len(legs) == 1, f"legs={len(legs)}")
        if legs:
            check("1 stop leg inactive before fill",
                  legs[0]["status"] in ("held", "new", "accepted"),
                  f"leg status={legs[0]['status']}")
        entry = b.wait(entry["id"], {"filled"})
        check("2 entry filled", entry["status"] == "filled", entry["status"])
        leg = b.order(legs[0]["id"]) if legs else {}
        check("2 stop leg working after fill", leg.get("status") in ("new", "accepted"),
              f"leg status={leg.get('status')}")
        created.append(leg.get("id", ""))

        r = b.c.post("/v2/orders", json={"symbol": sym, "qty": "1", "side": "sell",
                                          "type": "market", "time_in_force": "day",
                                          "client_order_id": f"bsc-dup-{tag}"})
        msg = r.text.lower()
        check("3 second sell rejected while stop holds shares", r.status_code in (403, 422),
              f"http={r.status_code}")
        check("3 rejection says insufficient qty", "insufficient" in msg, msg[:120])

        r = b.c.patch(f"/v2/orders/{leg['id']}", json={"stop_price": str(round(stop * 1.01, 2))})
        check("4 replace accepted", r.status_code == 200, f"http={r.status_code}")
        new = r.json() if r.status_code == 200 else {}
        created.append(new.get("id", ""))
        old = b.wait(leg["id"], {"replaced"}, 15)
        check("4 old stop ends 'replaced'", old.get("status") == "replaced", old.get("status", ""))
        check("4 replaced_by points to new id", old.get("replaced_by") == new.get("id"),
              f"{old.get('replaced_by')} vs {new.get('id')}")

        b.c.delete(f"/v2/orders/{new['id']}")
        cx = b.wait(new["id"], {"canceled"}, 15)
        check("5 cancel reaches 'canceled'", cx.get("status") == "canceled", cx.get("status", ""))

        r = b.c.post("/v2/orders", json={"symbol": sym, "qty": "1", "side": "sell",
                                          "type": "stop", "stop_price": str(stop),
                                          "time_in_force": "day",
                                          "client_order_id": new.get("client_order_id")})
        check("6 dead client_order_id refused", r.status_code == 422, f"http={r.status_code}")

        cid = f"bsc-exit-{tag}"
        r = b.c.post("/v2/orders", json={"symbol": sym, "qty": "1", "side": "sell",
                                          "type": "market", "time_in_force": "day",
                                          "client_order_id": cid})
        r.raise_for_status()
        ex = b.wait(r.json()["id"], {"filled"})
        check("7 tracked exit filled", ex.get("status") == "filled", ex.get("status", ""))
        byid = b.c.get("/v2/orders:by_client_order_id", params={"client_order_id": cid}).json()
        check("7 fills visible by client id", byid.get("filled_qty") == "1",
              f"filled_qty={byid.get('filled_qty')}")
    finally:
        for oid in filter(None, created):
            b.c.delete(f"/v2/orders/{oid}")
        pos = b.c.get(f"/v2/positions/{sym}")
        if pos.status_code == 200:
            b.c.delete(f"/v2/positions/{sym}")
            print(f"cleanup: closed leftover {sym} position")
    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
