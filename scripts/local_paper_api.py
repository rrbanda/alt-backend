"""Owner-operated loopback HTTP client; no browser, database access or broker writes."""

import argparse
import json
import time
import urllib.error
import urllib.request
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from jose import jwt


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest="action", required=True)
    commands.add_parser("accounts")
    commands.add_parser("enroll-account")
    commands.add_parser("sync").add_argument("account")
    preview = commands.add_parser("preview")
    for key in ("account", "asset", "symbol", "limit", "stop", "fee"):
        preview.add_argument(key)
    auth = commands.add_parser("authorize")
    for key in ("preview_file", "key_id", "signature_file"):
        auth.add_argument(key)
    commands.add_parser("receipt").add_argument("ticket")
    args = p.parse_args()
    c = json.loads(
        (
            Path.home() / ".local/share/alpharadar/paper-conformance-desk/local-owner.json"
        ).read_text()
    )
    now = int(time.time())
    token = jwt.encode(
        dict(
            sub=c["OWNER_SUBJECT"],
            scope="paper:paper-conformance-local",
            mode="PAPER",
            iss="alpharadar-desk",
            aud="alt-backend",
            iat=now,
            exp=now + 60,
        ),
        c["DESK_ASSERTION_SECRET"],
        algorithm="HS256",
    )
    h = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    data = None
    route = "accounts"
    if args.action == "enroll-account":
        h["Idempotency-Key"] = "independent-paper-existing-account-v1"
        data = dict(
            alias="Protected paper account",
            provider="ALPACA",
            method="BROKER_READ",
            accountType="TAXABLE",
        )
    elif args.action == "sync":
        h["Idempotency-Key"] = str(uuid4())
        route = f"accounts/{UUID(args.account)}/sync"
        data = {}
    elif args.action == "preview":
        route = "protected-paper-orders/preview"
        h["Idempotency-Key"] = str(uuid4())
        data = dict(
            accountId=args.account,
            assetId=str(UUID(args.asset)),
            symbol=args.symbol,
            limitUsd=args.limit,
            stopUsd=args.stop,
            maxFeeUsd=args.fee,
        )
    elif args.action == "authorize":
        preview = json.loads(Path(args.preview_file).read_bytes())
        raw = preview["canonicalManifest"].encode()
        if (
            sha256(raw).hexdigest() != preview["manifestDigest"]
            or json.loads(raw)["ticket"] != preview["ticketId"]
        ):
            p.error("Preview digest or ticket ID mismatch")
        sig = Path(args.signature_file).read_bytes()
        if len(sig) != 64:
            p.error("Expected 64 byte Ed25519 signature")
        route = "protected-paper-orders/authorize"
        h["Idempotency-Key"] = str(UUID(preview["ticketId"]))
        data = dict(
            previewKey=preview["previewKey"], enrolledKeyId=args.key_id, signatureHex=sig.hex()
        )
    elif args.action == "receipt":
        route = f"tickets/{UUID(args.ticket)}/receipt"
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    req = urllib.request.Request(
        "http://127.0.0.1:18848/api/v1/" + route,
        headers=h,
        data=json.dumps(data).encode() if data is not None else None,
    )
    try:
        with http.open(req, timeout=25) as res:
            print(json.dumps(json.load(res), indent=2))
    except urllib.error.HTTPError as e:
        raise SystemExit(
            f"FastAPI {e.code}: {json.load(e).get('error', 'REQUEST_FAILED')}"
        ) from None


if __name__ == "__main__":
    main()
