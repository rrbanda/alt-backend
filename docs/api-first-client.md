# How to connect a UI server to the backend

Use the UI server as the authenticated intermediary: the browser sends its session cookie to the UI server; the server verifies the session and authorizes the user for the requested account **before** calling either backend. Browser code never receives an Alpaca credential, Paper service key, desk assertion or signing secret.

## 1. Discover the routes available in your installation

From the local Podman host, inspect each listener separately (`curl` and `jq`):

```sh
curl -fsS --max-time 10 http://127.0.0.1:18851/openapi.json | jq '{version: .info.version, paths: (.paths | keys)}'
curl -fsS --max-time 10 http://127.0.0.1:18849/openapi.json | jq '{version: .info.version, paths: (.paths | keys)}'
```

The [vendored OpenAPI contract](../contracts/openapi.yaml) is the design and test reference. Each listener’s `/openapi.json` describes what that deployment actually exposes. Ports below are for the local installation; inside a separate UI container, `127.0.0.1` points to **that container**. Configure trusted server-side origins rather than accepting a URL from the browser.

| Listener | Use it for | Server credential |
|---|---|---|
| Paper reader `:18851` | `GET /api/v1/paper-service/{view}`: `status`, `positions`, `orders` (open only), `fills`, `performance`, `reconciliation` | `X-API-Key`, scoped to the specific view and pinned Paper account. See [issuing, rotating and revoking read keys](headless-standing.md). |
| Desk `:18849` | Strategy/watchlist, scan and signal evidence, and other desk routes listed by this listener | `Authorization: Bearer …`, using a short-lived assertion from the trusted desk server for the authenticated owner. A Paper read key is not a desk identity. |

## 2. Read positions from the UI server

This Python example uses `httpx`. Call it **only after** authorizing the browser session for `expected_account` (the backend desk account ID). `key` comes from the server’s secret store. Forward only fields the UI needs, with `Cache-Control: private, no-store`; do not log request headers or upstream bodies.

```python
import httpx

def read_positions(key: str, expected_account: str) -> dict:
    with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
        response = client.get(
            "http://127.0.0.1:18851/api/v1/paper-service/positions",
            headers={"X-API-Key": key},
        )
        response.raise_for_status()
        book = response.json()
    if (book.get("account") != expected_account or book.get("mode") != "PAPER"
            or book.get("view") != "positions" or book.get("basis") != "BROKER_ACCOUNT"
            or not isinstance(book.get("data"), list)):
        raise ValueError("Unexpected account or positions response")
    return {"observedAt": book["observedAt"], "positions": [
        {"symbol": row["symbol"], "qty": row["qty"]} for row in book["data"]
    ]}
```

A successful `200` with `data: []` means **no account positions at the observation time**. A timeout, non-2xx response or malformed payload means **positions unavailable**. Handle these separately in the UI server; never catch an error and return an empty list. Account positions can include holdings outside the strategy. The `performance` view reports attributed swing results; `realizedNetUsd: null` means pending, not zero.

## 3. Read a watchlist from the desk

For the same authorized desk account, use the trusted desk assertion issuer. The backend [verifies](../app/auth.py) HS256, issuer, audience, owner subject, installation scope, mode and a lifetime of at most five minutes. Derive those claims from the verified owner session and server configuration, never from browser parameters. In a server-side `httpx.Client` configured as above:

```python
response = client.get(
    "http://127.0.0.1:18849/api/v1/trading/watchlist",
    params={"accountId": expected_account},
    headers={"Authorization": f"Bearer {desk_assertion}"},
)
response.raise_for_status()
watchlist = response.json()
```

Use the response’s scan coverage and evidence when explaining a result. An empty watchlist alone does not prove a complete scan found no signals. Keep read handlers allowlisted; do not build a generic proxy that forwards arbitrary browser-selected paths, verbs or credential headers. Trading activation remains an operator action.

## Verify and troubleshoot

- Without credentials, the positions read should return `403`; a protected desk read without a bearer assertion should return `401`. Neither is an empty account.
- For a Paper `403`, check permission for that view, expiry and revocation. A binding `409` requires the operator to check the account mapping. A `5xx` or timeout means the read is unavailable.
- For a desk `401`, check assertion expiry, issuer and audience; for `403`, check owner, scope and mode. Keep signing material server-side.
- To exercise authentication and HTTP reads with fixtures, follow [Running tests](../README.md#running-tests) and run `python -m pytest -q tests/tickets/test_headless_control.py tests/surface/test_curl_desk.py`.
