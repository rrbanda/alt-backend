# WP01 — platform bootstrap

**Status:** HOLD. Do not implement until the owner releases the pre-coding hold for WP01 by name.

**Requirements:** AR-000. Acceptance BT5, BT6. Evidence E01 is the claim this packet must become able to support. E01 is not closed by writing the tests.

**Depends on:** a committed pin of both repositories. See [../README.md](../README.md). Intelligence ancestor named by the baseline: `6d493681c0fff6e9a55b415b2c265a040fe8b80b`. Intelligence HEAD observed while drafting: `c2e98316a9ac690e0ee367f73cd7978efa6066a2` plus the uncommitted backend-target edits. This repo's base: `2196c8b33d4a63bfb279425fc5930a5976fcf0b9` on `main`.

**Owner:** platform.

**Broker write:** none. No Alpaca or IBKR client is constructed. Missing broker settings yield unavailable. They do not select an alternate broker.

## Deliverable

A clean package in this repository, mapped from the illustrative `api/` layout:

- App factory and lifespan that do not start a scheduler or a broker client.
- Settings that fail closed when a required deployment value is missing or contradictory. `TRADING_MODE` defaults to `PAPER`. `BOT_MODE` defaults to `DISABLED`. `PAPER_AUTO_APPROVE` defaults to false and fails closed if set outside an isolated test grant (C10).
- Async SQLAlchemy engine and Alembic. Financial columns introduced here use `numeric(38,18)` with a named unit (C2).
- Scoped gate row that fails closed when missing. Do not create a global `trading_controls` singleton (C7).
- Job-lease table: scope, job kind, session window, fencing generation, cursor. No production process is elected in this packet (C5). Tests drive two claimants.
- Audit append inside the caller's transaction using the RFC 8785 envelope in the transaction contract (C4). Application role cannot update or delete those rows.
- Public liveness route. It performs no private probe, starts no job, and returns no session, account, or broker detail (BT5).
- Dependency intent taken from intelligence `api/pyproject.toml`. The image build copies application source before the editable install (C12). Do not add Celery, NautilusTrader, or the `anthropic` package in this packet.

## Permitted paths

`pyproject.toml`, `alembic.ini`, `Dockerfile`, `app/**`, `migrations/**`, `tests/platform/**`, and the command section of `README.md`.

Forbidden in this PR: `app/brokers/**`, order routes, ticket mutations, credential files, `.env` with real values, and any file in `alpharadar-intelligence`.

## Principals

Anonymous caller of liveness. Test identities for reader, publisher, and signer. Those grants cannot substitute for one another (U3, BT5). No gateway principal exists yet.

## Negative tests

1. Missing required config: the process refuses to serve an actionable route. Liveness may report process up only.
2. Repeated public liveness calls insert zero job rows and zero audit events.
3. A settings object with no broker keys does not construct a broker and does not infer paper versus live from key text.
4. Migrate an empty database and a database that already has a prior schema version, including a row that represents a manual-pending case and a partially filled case (BT6).
5. Session A flushes an intent and does not commit. Session B sees nothing. Session A rolls back. A test double of external I/O records zero calls (C1, X5's failed-commit side).
6. Session A commits. Session B reads the same row before any external call is allowed.
7. Two overlapping lease claims for one scope, job kind, and window produce one winner. The stale generation cannot commit a result (BT6).
8. A restored database with writes disabled records zero new dispatch rows.
9. A wrong-scope request fails with a safe denial and no auth override fixture (B11 / testing skill).
10. Concurrent audit append plus a rolled-back append leaves a contiguous chain from the trusted head (BT4's chain half). A missing tail fails verification.
11. Round-trip `0.0025`, `0.005`, and `0.0075` through the database as exact fractions (BT3's precision half).

## Expected output

`pytest` command documented in `README.md`, run from a clean checkout, exits 0 on the tests above and exits non-zero when any one of them is inverted. The command does not exist today. This packet creates it. A green local run is not E01 until the clean-build, lock, migration, and file map are recorded by the owner.

## Out of scope

Household import, PEAD math, risk sizing, ticket claim, broker adapters, notifications delivery, and restore drills against a real provider. Those are WP02–WP08.

## Conflicts that bind this packet

C1, C2, C4, C5, C6, C7, C10, C11, C12. See [../conflict-register.md](../conflict-register.md).
