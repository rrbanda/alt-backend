"""AR-002: local operator interface. No signer, release or credential enrollment."""

import argparse
import asyncio
import json
from pathlib import Path

from app.services import external_actions as service


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="op", required=True)
    p = sub.add_parser("prepare")
    for name in ("desk", "key-id", "asset", "symbol", "expires-at"):
        p.add_argument("--" + name, required=True)
    p.add_argument("--kind", choices=sorted(service.broker.KINDS), required=True)
    p.add_argument("--units", type=int, required=True)
    p.add_argument("--stop")
    p.add_argument("--limit")
    p = sub.add_parser("authorize")
    p.add_argument("packet", type=Path)
    for op in ("status", "dispatch", "reconcile", "expire"):
        sub.add_parser(op).add_argument("ref")
    args = vars(parser.parse_args())
    op = args.pop("op")
    if op == "authorize":
        packet = json.loads(args["packet"].read_text())
        result = await service.authorize(packet["terms"], packet["signature"])
    else:
        result = await getattr(service, op)(**args)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
