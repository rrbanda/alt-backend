"""AR-001/006: local transport client. No broker or database credentials required."""

import argparse
import asyncio
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values


async def consume(client, base):
    from app.research.decisions import digest
    from app.routers.strategy_agent import claim_token
    from app.strategy_agent_worker import evaluation_body

    r = await client.post(
        base + "/internal/hermes/strategy-work/claim",
        headers={"Authorization": "Bearer " + claim_token()},
    )
    r.raise_for_status()
    job = r.json()
    p = job["work"]
    if p is None:
        return False
    if digest({k: v for k, v in p.items() if k != "packetDigest"}) != p["packetDigest"]:
        raise ValueError("Invalid packet digest")
    response = await client.post(
        base + f"/strategy-runs/{p['runId']}/signals/{p['signalId']}/agent-evaluation/result",
        headers={
            "Authorization": "Bearer " + job["resultAssertion"],
            "Idempotency-Key": p["evaluationId"],
        },
        json=await evaluation_body(p),
    )
    response.raise_for_status()
    return True


async def main(once=False):
    from app.config import settings

    base = settings.STRATEGY_AGENT_ORIGIN.rstrip("/")
    u = urlsplit(base)
    if not (
        settings.TRADING_MODE == "PAPER"
        and settings.BOT_MODE == "DISABLED"
        and u.hostname == "127.0.0.1"
        and u.scheme == "http"
        and not (u.username or u.password or u.path or u.query or u.fragment)
        and len(settings.STRATEGY_NATIVE_CLAIM_KEY) >= 32
    ):
        raise ValueError("Expected scoped localhost research API")
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5) as c:
        while True:
            try:
                await consume(c, base + "/api/v1")
            except (ValueError, TimeoutError, httpx.HTTPError) as exc:
                if once:
                    raise
                logging.warning("Strategy delivery unavailable: %s", type(exc).__name__)
            if once:
                return
            await asyncio.sleep(1)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--once", action="store_true")
    p.add_argument("--profile", type=Path)
    args = p.parse_args()
    if args.profile:
        for name in ("strategy.env", "claim.env"):
            f = args.profile / name
            if f.stat().st_mode & 0o077:
                raise ValueError("Private owner-only profile required")
            os.environ.update(
                {k: v for k, v in dotenv_values(f, interpolate=False).items() if v is not None}
            )
    asyncio.run(main(args.once))
