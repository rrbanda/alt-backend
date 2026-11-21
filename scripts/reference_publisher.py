"""Run from the checkout with python -m scripts.reference_publisher."""

import argparse
import asyncio
import sys
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI, Request, Response

from app.services import reference_publisher as pub


def create_app(root: Path, clock: Callable[[], datetime] = pub.utcnow) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.get("/v1/{purpose}/{day}/{native}/{asset}.json")
    def get(purpose: str, day: str, native: str, asset: str, request: Request) -> Response:
        headers = {"Cache-Control": "no-store, no-transform"}
        if purpose not in {"alpaca-paper", "aapl-probe"}:
            return Response(status_code=404, headers=headers)
        source = root if purpose == "alpaca-paper" else root / "aapl-probe"
        try:
            d = date.fromisoformat(day)
            if d.isoformat() != day:
                raise ValueError
            pub._id(native)
            pub._id(asset)
        except ValueError:
            return Response(status_code=404, headers=headers)
        try:
            status, body, tag = pub.lookup(
                source, native, asset, d, request.headers.get("If-None-Match"), clock()
            )
        except (ValueError, KeyError, TypeError, OSError):
            return Response(status_code=503, headers=headers)
        if tag:
            headers["ETag"] = tag
        return Response(body, status_code=status, headers=headers, media_type="application/json")

    return app


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--store", required=True, type=Path, help="existing private local directory")
    sub = p.add_subparsers(dest="command", required=True)
    refresh = sub.add_parser("refresh")
    withdraw = sub.add_parser("withdraw")
    for cmd in (refresh, withdraw):
        cmd.add_argument("--native", required=True)
        cmd.add_argument("--asset", required=True)
        cmd.add_argument("--aapl-probe", action="store_true")
    refresh.add_argument("--packet", required=True, type=Path)
    refresh.add_argument("--approved-sha256", required=True)
    refresh.add_argument("--blobs", required=True, type=Path)
    withdraw.add_argument("--day", type=date.fromisoformat, required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--port", type=int, default=8108)
    args = p.parse_args()
    if args.command == "serve":
        import uvicorn

        uvicorn.run(create_app(args.store), host="127.0.0.1", port=args.port, access_log=False)
        return
    try:
        if args.command == "refresh":
            asyncio.run(
                pub.refresh(
                    args.store,
                    args.native,
                    args.asset,
                    packet=args.packet,
                    approved_sha=args.approved_sha256,
                    blobs=args.blobs,
                    mechanical=args.aapl_probe,
                )
            )
            print("REFERENCE_PUBLISHED")
        else:
            pub.withdraw(
                args.store / "aapl-probe" if args.aapl_probe else args.store,
                args.native,
                args.asset,
                args.day,
            )
            print("REFERENCE_WITHDRAWN")
    except Exception as exc:
        # Avoid account IDs, filesystem paths and Pydantic's input dumps.
        print(f"REFERENCE_OPERATION_FAILED ({type(exc).__name__})", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
