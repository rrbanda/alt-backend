"""Private named-volume Unix sockets. Fixed read operations only (no HTTP forwarding)."""

import asyncio
import base64
import fcntl
import json
import os
import re
from datetime import UTC, date, datetime
from pathlib import Path

from app.brokers import alpaca_paper as alpaca
from app.research.decisions import digest
from app.services.standing_swing import native_ref
from app.services.validation_book import account_sample
from scripts.capture_momentum_session import fetch

SOCKETS = {
    "capture": "/reads/feed/read.sock",
    "observer": "/reads/book/read.sock",
    "api": "/reads/api/read.sock",
}
LIMIT = 32 * 1024 * 1024


def allow(condition):
    if not condition:
        raise ValueError("READ_PROJECTION_DENIED")


def token(p, keys):
    allow(set(p) in (keys, keys | {"page_token"}))
    if "page_token" in p:
        allow(isinstance(p["page_token"], str) and 0 < len(p["page_token"]) <= 4096)


async def project(channel, req, native, *, read=alpaca.read, book=account_sample):
    if channel == "api":
        allow(
            set(req) == {"op", "account"}
            and req["account"] == native
            and req["op"] in ("positions", "orders", "fills", "reconciliation")
        )
        s = await book(native)
        allow(s["native"] == native and s["reconciled"] is True)
        if req["op"] == "fills":
            data = [r for r in s["activities"] if r["activity_type"] == "FILL"]
        elif req["op"] == "reconciliation":
            data = {k: s[k] for k in ("reconciled", "accountEquity", "bookedCash", "openOrderIds")}
        else:
            data = s[req["op"]]
        return dict(observedAt=s["at"].isoformat(), data=data)
    if channel == "observer":
        allow(req == {"op": "minute"})
        s = await book(native)
        now = datetime.now(UTC)
        allow(
            s["native"] == native
            and s["reconciled"] is True
            and 0 <= (now - s["start"]).total_seconds() <= 5
            and s["start"] <= s["at"] <= now
        )
        return dict(
            native=native,
            start=s["start"].isoformat(),
            at=s["at"].isoformat(),
            holdings={
                p["asset_id"]: [p["symbol"], str(p["qty"]), str(p["market_value"])]
                for p in s["positions"]
            },
            bookRef=native_ref(s),
            activityRef=digest(sorted([r["id"], digest(r)] for r in s["activities"])),
        )
    allow(channel == "capture" and set(req) == {"op", "params"} and isinstance(req["params"], dict))
    p = req["params"]
    op = req["op"]
    if op == "assets":
        allow(p in ({"asset_class": "us_equity"}, {"asset_class": "us_equity", "status": "active"}))
        return await read("/assets", p, shape=list)
    if op == "bars":
        token(p, {"start", "end", "symbols", "feed", "timeframe", "adjustment", "asof", "limit"})
        allow(
            p["feed"] == "sip"
            and p["timeframe"] == "1Day"
            and p["adjustment"] == "split"
            and type(p["limit"]) is int
            and p["limit"] == 10000
            and re.fullmatch(r"[A-Z0-9.-]{1,24}(,[A-Z0-9.-]{1,24}){0,90}", p["symbols"])
        )
        date.fromisoformat(p["asof"])
        for k in ("start", "end"):
            alpaca.stamp(p[k])
        return await read("/stocks/bars", p, market=True)
    if op == "actions":
        token(p, {"start", "end", "limit"})
        allow(type(p["limit"]) is int and p["limit"] == 1000)
        for k in ("start", "end"):
            date.fromisoformat(p[k])
        return await read("/corporate-actions", p, market=True, version="v1")
    if op == "public":
        allow(set(p) == {"url"} and isinstance(p["url"], str))
        url = p["url"]
        allow(
            re.fullmatch(
                r"https://www\.nasdaqtrader\.com/dynamic/SymDir/(nasdaqlisted|otherlisted)\.txt",
                url,
            )
            or re.fullmatch(
                r"https://api\.nasdaq\.com/api/calendar/earnings\?date=\d{4}-\d\d-\d\d", url
            )
        )
        return base64.b64encode(await asyncio.to_thread(fetch, url)).decode()
    raise ValueError("READ_PROJECTION_DENIED")


async def serve(native):
    sem = asyncio.Semaphore(4)
    # Do not unlink a socket still owned by the previous credential holder.
    # Keep the file descriptor until both read listeners and the API listener exit.
    lease = open("/reads/feed/boundary.lock", "a")
    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)

    async def handle(channel, r, w):
        try:
            async with asyncio.timeout(30), sem:
                req = json.loads(await r.readline())
                raw = json.dumps(
                    {"ok": await project(channel, req, native)}, default=str, separators=(",", ":")
                ).encode()
                allow(len(raw) <= LIMIT)
                w.write(raw + b"\n")
                await w.drain()
        except Exception:
            w.write(b'{"error":"READ_UNVERIFIED"}\n')
        finally:
            w.close()

    servers = []
    for channel, name in SOCKETS.items():
        p = Path(name)
        if p.is_socket():
            p.unlink()
        s = await asyncio.start_unix_server(
            lambda r, w, c=channel: handle(c, r, w), path=name, limit=16384
        )
        os.chmod(p, 0o600)
        servers.append(s)
    try:
        await asyncio.gather(*(s.serve_forever() for s in servers))
    finally:
        for s in servers:
            s.close()
        lease.close()


async def request(channel, req):
    async with asyncio.timeout(32):
        r, w = await asyncio.open_unix_connection(SOCKETS[channel], limit=LIMIT + 1)
        try:
            w.write(json.dumps(req, separators=(",", ":")).encode() + b"\n")
            await w.drain()
            obj = json.loads(await r.readline())
            if set(obj) != {"ok"}:
                raise ValueError("READ_UNVERIFIED")
            return obj["ok"]
        finally:
            w.close()


async def market_read(path, params, **kw):
    op = {"/assets": "assets", "/stocks/bars": "bars", "/corporate-actions": "actions"}[path]
    return await request("capture", dict(op=op, params=params))


def public_fetch(url):
    return base64.b64decode(
        asyncio.run(request("capture", {"op": "public", "params": {"url": url}})), validate=True
    )
