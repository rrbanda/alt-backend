# Conflict register

Recorded 2026-11-18. No winner is invented. Where the source hierarchy already names a controlling document, that document is cited and the older example is left for the owner to edit. Where two approved documents disagree, the affected behavior stays unavailable.

Controlling persistence design: intelligence `docs/03-contracts/backend-transactions.md`.

The backend-readiness review findings B01, B02, B04, B05, and B07 are already reflected in the current text of `be-api-architecture`, `be-sqlalchemy-patterns`, `be-services-patterns`, `be-orders`, `be-events`, `be-alerts`, `be-health`, `be-settings`, `be-audit`, and `be-market`. Those skills point at the transaction contract. The items below are the conflicts that remain in older examples or between approved documents.

## C1 — request-scoped auto-commit example

`skills/implementation/be-python-patterns/SKILL.md` shows `get_db` yielding a session and calling `session.commit()` after the request finishes.

`docs/03-contracts/backend-transactions.md` says a unit of work is a short transaction, services may flush and must not commit the caller's session, and no transaction or row lock is held during network I/O. `be-api-architecture` and `be-orders` require a known successful commit of the intent before broker I/O, then a new transaction for the observation.

**Until the owner updates the example:** entry points commit only the database unit of work. Gateway, ingestion, and reconciliation open their own sessions. A route that performs network I/O does not keep the first transaction open across that call. WP01's second-session test is the check: a flush that is not committed is invisible to the other session and produces no external I/O.

## C2 — precision examples

`docs/02-architecture/implementation-decisions.md` under "Money Precision" quantizes every dollar amount to `0.01` and every price to `0.0001`.

`docs/02-architecture/database-schema.md` opens with `Numeric(38,18)` and says later column tables are historical projections. Those later tables still show `Numeric(14,4)`, `numeric(12,4)`, `numeric(6,2)`, `Numeric(8,6)`, and `numeric(14,2)`.

`docs/03-contracts/backend-transactions.md` requires canonical decimal strings, one declared unit per field, and exact `numeric(38,18)` for WP-1 values, ratios, prices, quantities, and intermediate risk values. Overflow is rejected. Quantize at the documented provider tick and rounding direction before signing. Display rounding happens at presentation. `0.0025`, `0.005`, and `0.0075` persist exactly. A 5 percentage-point threshold is stored as 5.0 percentage points or normalized once to the fraction 0.05, and the chosen unit is named.

**Until the owner updates the examples:** new columns use `numeric(38,18)` plus an explicit unit. Historical column types are not copied. Whole-share rounding applies to PEAD order units. Plan-fund units may be fractional.

## C3 — WAL shape

`docs/02-architecture/database-schema.md` section `order_wal` says the listed fields are a joined projection, not columns to mutate. The same section still includes nullable `broker_response` and a `reconciled` boolean, and says startup should query `reconciled = false`.

The transaction contract requires append-only intent, dispatch, and observation events, plus a separately mutable projection. There is no `UPDATE` of broker response or reconciled state on the immutable event.

**Until the owner updates the schema page:** startup recovery reads immutable dispatch and observation events. The mutable projection may carry reconciliation status. The intent row does not.

## C4 — audit hash contents

`database-schema.md` hashes `prev_hash + event_id + event_type + timestamp + payload` and uses a `bigserial` id as the chain order. The first row uses `GENESIS`.

The transaction contract uses a per-scope chain head, an explicit sequence, `GENESIS`, and one SHA-256 over a versioned RFC 8785 envelope that includes the exact persisted UTC timestamp, event ID, actor, scope, event type, causal refs, previous hash, and redacted payload. Unique `(scope, sequence)` and `(scope, event_id)`. Application roles cannot update or delete. A rolled-back append does not advance the head.

**Until the owner updates the schema page:** implement the transaction-contract envelope. Do not hash a newly generated timestamp at verify time. `be-audit` already says this. The schema column list does not override it.

## C5 — scheduler process, open

`skills/implementation/be-stack/SKILL.md` specifies APScheduler `AsyncIOScheduler` inside the FastAPI lifespan, in the same process, and rejects a separate worker queue. Celery is listed as not in the stack.

`skills/implementation/be-jobs/SKILL.md` says one elected scheduler owns a job window, APScheduler supplies timing, and PostgreSQL holds the unique window, lease generation, and cursor. Replica count must not multiply results. Public GETs do not launch jobs. A missed order is not replayed.

`docs/02-architecture/working-product-architecture.md` requires database job leases per environment and session, and a separate gateway worker. It says to avoid a scheduler per API replica.

The readiness review B10 asks for an out-of-process watchdog and no startup auto-dispatch. The review is an engineering recommendation. It does not by itself amend DEC-10 or `be-stack`.

**No mechanism is selected here.** Do not add Celery. Do not start jobs from a public route or from process startup. WP01 may add the lease table and a test that two claimants produce one fenced outcome. Production process topology waits for an owner choice recorded against DEC-10.

## C6 — error body, unresolved shape

`docs/03-contracts/error-handling.md` is DRAFT. It requires `error`, `message`, and optional `details`. Some examples put a JSON number in `details` and describe quantity as a positive integer.

`docs/03-contracts/api-routes.md` says the WP-1 error format is that contract, and that historical examples do not supersede it. The route catalog still shows `error` as a bare string.

`docs/03-contracts/investment-decision.md` and `ticket-interfaces.md` require distinct results for unauthenticated, forbidden, validation, conflict, stale, expired, pending, and unavailable. Wire money and units are decimal strings. A reused idempotency key with different terms is a conflict, not a generic retry.

DRAFT error-handling does not outrank the approved ticket semantics. The JSON keys are not frozen.

**Until the owner freezes one v1 schema:** each packet documents the body for the routes it adds and does not invent a third shape. WP01's public liveness body is side-effect-free and contains no account data. Mutation routes wait for their packet. Unknown enums stay disabled. Fractional plan units remain legal. Retired `/api/discover` and `/api/proposals` mutations are not implemented as a second authorization path.

## C7 — singleton trading controls

`database-schema.md` says `trading_controls` is a singleton with `id = 1`, and a missing row means no trading.

The transaction contract scopes rows by environment and installation. ADR-0002 requires paper and live isolation. One global row cannot represent both.

**Until the owner updates the schema page:** gate state is scoped. A missing or invalid scope fails closed for that scope. Redis is not the gate.

## C8 — emergency liquidation, approved documents disagree

DEC-06, status APPROVED, and `CONFIG.md` `CIRCUIT_DRAWDOWN_HARD_STOP_PCT` say a 10% drawdown initiates managed portfolio closure, exiting positions largest-loser first.

`docs/03-contracts/investment-decision.md` and `backend-transactions.md` say there is no account-wide liquidation. Freeze closes the new-entry gate. In-flight attempts are reconciled. External holdings are not sold. Q1 says discretionary emergency liquidation needs separate exact authority. Q1 is open.

**Affected path stays unavailable.** Packets may close the entry gate, preserve existing protection, and record an incident. They do not submit an account-wide liquidation or cancel every child order.

## C9 — beta used as correlation, and the stop seed

DEC-06 counts beta above 0.70 as 1.5× heat. Baseline Q2 says beta is not correlation and that the exposure method is not approved.

`docs/01-trading/strategy-spec.md` marks the Wilder ATR seed, reference price, and tick policy as freeze decision Q2.

**Until Q2 is recorded:** heat does not treat beta as correlation. PEAD research fixtures may compute S1–S4 from the oracle's given inputs. They do not freeze a production stop seed or emit an actionable ticket.

## C10 — paper auto-approve

`CONFIG.md` `PAPER_AUTO_APPROVE` defaults to false and says a true value is only for test or CI paper, never live.

`AGENTS.md` says an LLM does not hold live broker credentials or call live order submission. `be-settings` says there is no chat or browser toggle for paper auto-approval.

**Until the owner narrows the test grant:** the setting defaults false. A true value outside an isolated test grant fails closed. No packet enables it. No packet lets model output flip it.

## C11 — "code wins" sentence

`skills/implementation/be-backend/SKILL.md` says that when a product skill and the code disagree, the code in `api/` wins. This repository has no application code. `AGENTS.md` ranks approved documents above skills and model suggestions.

**Follow `AGENTS.md`.** An empty scaffold or a later module does not override a contract. The sentence needs an owner edit.

## C12 — reference Dockerfile

Intelligence `api/Dockerfile` copies `pyproject.toml`, runs `pip install -e .`, and only then copies the rest of the sources. The readiness review marks that order as B10. The file is reference scaffolding.

**WP01 does not copy that order.** The image installs the package from a source tree that already contains the application. This repo's `api/` path in the intelligence checkout is not the implementation tree.

## C13 — watchlist table versus DEC-20

`database-schema.md` lists a `watchlist` table. DEC-20, APPROVED, says the user-curated `/watchlist` route is not built in V1. The uncommitted AR-007 and DEC-20 clarification name "Strategy Watchlist" as the PEAD selection list inside Trading. It is not a user-managed list.

**Do not add a user-curated watchlist table or route in V1.**

## C14 — AR-006 is DRAFT

`specs/AR-006-alpha-research.md` is DRAFT and awaiting owner sign-off. `backlog.md` M2 describes the same milestone and is also DRAFT.

**WP04 may reproduce offline oracles.** It does not assign `PAPER_ELIGIBLE` or open a broker path.

## C15 — draft milestone list

`docs/04-delivery/backlog.md` M0–M4 is DRAFT context. It does not override WP01–WP08, Q1–Q5, or this register.

## C16 — historical route catalog

`api-routes.md` still catalogs discover and proposal mutations, including execute and a deprecated update. `ticket-interfaces.md` says those surfaces delegate to one decision service or remain read-only.

**Do not implement those mutations in WP01.** A later packet that needs a read model uses the ticket operations and one error vocabulary.

## Owner edits that would close items

| ID | Edit that closes it | Packet blocked meanwhile |
|---|---|---|
| C1 | Replace the auto-commit example with the short unit-of-work rule | WP01 implements the contract, not the example |
| C2 | Remove the blanket 2-decimal and 4-decimal quantize snippet, or mark it display-only | WP01 storage uses `numeric(38,18)` |
| C3 | Delete the mutable WAL column recipe | WP06 |
| C4 | Replace the audit column hash recipe | WP01 chain test |
| C5 | Record the process topology on DEC-10 | Production scheduler only. Lease test may proceed under the hold once WP01 is released |
| C6 | Freeze one error schema | First mutation packet |
| C7 | Replace the singleton control row with a scoped gate | WP01 gate default |
| C8 | Q1 exact emergency authority, or an explicit deferral | Any liquidation path |
| C9 | Q2 stop seed, costs, and exposure method | Actionable PEAD tickets |
| C10 | Confirm the test-only auto-approve grant | Nothing, while the default stays false |
| C11 | Remove the "code wins" sentence | None, if agents follow AGENTS.md |
| C12 | Leave the intelligence Dockerfile as scaffolding | WP01 image |
| C13 | Mark the schema watchlist table as out of V1 | None if it is not created |
| C14 | Owner sign-off of AR-006 | Status promotion |
| C16 | Retire or relabel the old mutation examples | None if they are not built |
