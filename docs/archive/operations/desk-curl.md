# Desk acceptance (AR-000 / ENTRY-1 and AR-005 / K1)

Pinned V1 `0.24.0` source: intelligence commit `f640a8772e78b654444cd5091aa6af7146f8cbb4`,
vendored at `contracts/openapi.yaml`. FastAPI's `/openapi.json` describes the running
implementation. The vendored spec is the test oracle, not a replacement for that export.

With a dedicated loopback PostgreSQL `*_test` database and CREATEDB role:

```sh
python -m pip install -e '.[dev]'
TEST_DATABASE_URL=postgresql+asyncpg://ci@127.0.0.1/backend_ci_test \
  python -m pytest -q tests/surface/test_curl_desk.py
```

The runner starts Uvicorn against a new migrated sibling database, generates a random
signer for this isolated test, issues a test-only assertion, and runs actual curl commands
without application table seeding. It checks canonical schemas, concurrent enrollment,
conflict and readback, and a document-linked import preview and confirmation. All IDs
come from preceding HTTP results. `PLAN_401K` manual enrollment uses the same identifier
for the participant's account and plan and returns a `rel="plan-menu"` Link.

The full-statement reader supports participant JSON with `observedDate`, IANA `timezone`,
`currency: USD`, `kind: FULL`, `cashTreatment: INCLUDED_IN_ROWS`, exact-string
`controlTotalUsd`, canonical `rows`, and a `costBasisPerUnitUsd` map keyed by fund ID.
Source fields, file digest, rows, control total and current base must match. A confirmed
participant statement is not evidence of a received paycheck, a qualified fund menu,
or authority for an exchange. PDFs can be staged, not automatically interpreted.

For the Next.js Accounts screen configure `ALT_BACKEND_ORIGIN` and `DESK_ORIGIN` as
absolute origins without trailing slash. Set `OWNER_SUBJECT` to the enrolled Auth.js user
ID. Set `DESK_ASSERTION_SECRET`, `OWNER_SUBJECT`, `ENVIRONMENT`, `INSTALLATION_ID`,
`TRADING_MODE`, `DESK_ISSUER` and `DESK_AUDIENCE` consistently on the servers.
Use the default issuer/audience on both sides if omitted. Never set a signing secret
in a `NEXT_PUBLIC_*` variable. Deploy migration `0005` before changing the client.
