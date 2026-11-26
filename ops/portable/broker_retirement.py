"""AR-004 / BT1: read-only broker-key retirement evidence. No order APIs."""

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime

import httpx

PAPER_ACCOUNT = "https://paper-api.alpaca.markets/v2/account"


def tag(credential):
    key_id, secret = credential
    if not key_id or not secret:
        raise ValueError("BROKER_CREDENTIAL_MISSING")
    # Commit both components. A typo/substitute secret yielding 401 is not
    # proof of retirement of the originally working credential.
    return hmac.new(
        secret.encode(), b"paper-fence:v1:" + key_id.encode(), hashlib.sha256
    ).hexdigest()


def get(client, credential):
    try:
        return client.get(
            PAPER_ACCOUNT,
            headers={"APCA-API-KEY-ID": credential[0], "APCA-API-SECRET-KEY": credential[1]},
        )
    except httpx.HTTPError:
        raise ValueError("BROKER_FENCE_TRANSPORT_UNVERIFIED") from None


def active(client, credential, native):
    r = get(client, credential)
    if r.status_code != 200 or r.json().get("id") != native:
        raise ValueError("BROKER_FENCE_ACCOUNT_NOT_VERIFIED")


def witness_before(client, credential, native):
    active(client, credential, native)
    return dict(account=native, oldTag=tag(credential), at=datetime.now(UTC).isoformat())


def receipt_ref(prior):
    return hashlib.sha256((json.dumps(prior, sort_keys=True) + "\n").encode()).hexdigest()


def witness_after(client, old, new, native, prior, *, approved_ref, window_start, window_end):
    # `prior` must come from immutable pre-retirement evidence, NOT from the
    # candidate's environment or an owner-entered assertion.
    if not hmac.compare_digest(receipt_ref(prior), approved_ref):
        raise ValueError("RETIREMENT_RECEIPT_CHANGED")
    if not window_start <= datetime.fromisoformat(prior["at"]) <= datetime.now(UTC) < window_end:
        raise ValueError("RETIREMENT_WINDOW_NOT_CURRENT")
    if prior["account"] != native or not hmac.compare_digest(prior["oldTag"], tag(old)):
        raise ValueError("RETIRED_CREDENTIAL_NOT_BOUND")
    # Some providers may retain an identifier during secret rotation.
    # Require different secret material and independent rejection of the old pair.
    if hmac.compare_digest(old[1], new[1]):
        raise ValueError("DISTINCT_BROKER_CREDENTIAL_REQUIRED")
    began = time.monotonic()
    active(client, new, native)
    if get(client, old).status_code != 401:
        raise ValueError("BROKER_RETIREMENT_NOT_CONFIRMED")
    active(client, new, native)
    if time.monotonic() - began > 10 or datetime.now(UTC) >= window_end:
        raise ValueError("BROKER_RETIREMENT_WITNESS_STALE")
    return dict(
        account=native,
        beforeRef=approved_ref,
        oldTag=tag(old),
        newTag=tag(new),
        at=datetime.now(UTC).isoformat(),
    )


def paper_client():
    return httpx.Client(timeout=3, verify=True, follow_redirects=False, trust_env=False)
