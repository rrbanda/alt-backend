# Alpaca Paper backend (AR-002/003, E04 read evidence)

Install the backend including `alpaca-py` and apply the existing Alembic migrations.
Use `ENVIRONMENT=paper`, `TRADING_MODE=PAPER`, `BOT_MODE=DISABLED`. Inject `ALPACA_KEY_ID`,
`ALPACA_SECRET_KEY` and `ALPACA_EXPECTED_ACCOUNT_NUMBER` into the backend from secret storage.
The only accepted trading origin is `https://paper-api.alpaca.markets` (optional `/v2`).
Market data uses `data.alpaca.markets` with `ALPACA_DATA_FEED=iex` by default.
SIP requires separate entitlement. There is no feed or host fallback.

With the normal short-lived owner assertion in `DESK_TOKEN`, enroll once, then use the
returned desk account ID. Never send Alpaca credentials to these routes.

```sh
api=http://localhost:8000/api/v1
auth="Authorization: Bearer $DESK_TOKEN"
account=$(curl -fsS -H "$auth" -H 'Idempotency-Key: paper-enrollment-1' \
  --json '{"alias":"Paper","accountType":"TAXABLE","provider":"ALPACA","method":"BROKER_READ"}' \
  "$api/accounts" | jq -er '.accountId')
curl -fsS -H "$auth" "$api/positions?accountId=$account"
curl -fsS -H "$auth" "$api/accounts/$account/broker-observations"
curl -fsS -H "$auth" "$api/market/quotes?instrumentId=SPY"
```

`orders` is the desk ticket view. External broker orders have no desk ticket and appear
in the additional `broker-observations` route, alongside balances, buying power and
fill activity. Buying power is not settled cash. Orders cover at most 500 recent
parents plus returned children. Fills page with `fillCursor`. Positions have independent
quantities; strategy attribution and protection require more evidence.
`accounts/{id}/history` returns the previous month's daily equity, with unknown external
flows. Market routes support clock, calendar, display quotes, raw daily bars, and news.
`GET /risk?accountId=...` binds observed equity to the funded account; it returns `BLOCK`
while settled cash, exposure and regime are unqualified.

`POST /accounts/{id}/sync` and `POST /reconciliations` persist a job, commit it before
processing, and return a polling reference. A successful read can still yield
`UNRESOLVED`: the sample is not a complete reconciliation of executions, corrections,
fees or stop coverage. `python -m app.services.paper_sync` resumes pending reads after
a process restart. Production deployments must arrange periodic recovery.

## Evidence and execution limits

`tests/provider/test_alpaca_curl.py` starts Uvicorn with a fresh migrated local PostgreSQL
database and calls these operations through curl. Run with `ALPACA_READ_PROBE=1`,
the private paper bindings above and the `TEST_DATABASE_URL` described in `desk-curl.md`.
Default tests use no provider credentials. The credentialed run verified successful
paper reads; it did not create orders or prove partial-fill recovery.

[Alpaca OTO documentation](https://docs.alpaca.markets/us/docs/orders-at-alpaca#oto-orders)
describes one group time-in-force and no independently settable stop time-in-force.
An entry that must expire at the close and a stop that must persist overnight cannot
be presumed equivalent to a single group DAY or GTC. Activation after a partial fill
also needs provider proof. **E04 execution is unqualified**: do not enable submission,
edit signed terms, add a take-profit, or issue a replacement order on timeout.
The remaining product dependencies include point-in-time earnings/consensus for PEAD,
corporate-action coverage and a qualified risk, protection and exit path. Decisions on
different order semantics need strategy-owner approval under DEC-01/07/17.
