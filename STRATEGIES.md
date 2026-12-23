# Strategy Inventory

This repo contains one trading strategy: **ALT-ORB-01**.

---

## ALT-ORB-01 — Opening Range Breakout (ACTIVE)

**Status:** Autonomous paper trading, runs every market day.  
**Code:** `app/orb_*.py`  
**Worker:** `orb_worker.py` → deployed as `orb-worker` pod  
**Authorization:** `ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true`  
**Version:** `app.research.alt_orb.VERSION` (sessions record `ALT-ORB-01.1.0.0`); the unused `/api/v1/strategies` catalog was removed on 2026-12-18  
**Docs:** `docs/` — architecture, module-map, data-model, testing-guide (operator runbook: rrbanda/alt-infra `ops/RUNBOOK.md`)  

Deployed from the private deploy repo rrbanda/alt-infra (`ansible/deploy.yml`).

---

## ALT-SWING-01 — Regime-gated relative-strength swing (RESEARCH, FAILED G1 2026-12-23)

- **Status:** never traded. The pre-registered history test failed in development (alt-data
  `T-2026-12-23-swing-relative-strength`, F-0009); the holdout is unopened.
- **Code:** `app/swing/` is a pure rule core; `backtest/swing/` holds the survivorship-v4 panel,
  simulator and metrics; trials run through `scripts/swing_trial.py`.
- **Next life:** this code becomes the primitives and simulator of the Strategy SDK (ADR-010).

---

## ALT-MOM-01 — Momentum Breakout (REMOVED 2026-12-17)

ALT-MOM-01 was a swing-style end-of-day momentum strategy. It was never part of the
ALT-ORB-01 deployment, and its code was removed from this repo on 2026-12-17. The
workers, services, routers, scripts, tests and docs are in git history: `604b43c` is
the last commit that has all of them (for example `git show 604b43c:app/momentum_worker.py`).

The database schema was dropped afterwards by migration `0078_drop_alt_mom_tables`: every
table, view and trigger function created by the ALT-MOM-era migrations 0037-0065, with the
matching ORM models and SQL grant files (`ops/portable/observer.sql`,
`scripts/validation_once_acl.sql`, `scripts/protected_legacy_acl.sql`). Older platform tables
(`tickets`, `accounts`, `trading_gates`, `reservations`, ...) are kept because current code or
foreign keys still use them. The data is in the pre-deploy dump taken before that migration
ran (`~/.altoguarda/backups/pre-deploy-*.dump`).

What was kept on purpose:

- **`app/standing_read_api.py`**, the reader pod's entry point. Despite the name, it is not
  ALT-MOM: it serves the intelligence export and `/health`, `/health/ready`. Its
  `/api/v1/paper-service` mount (ALT-MOM trading gates and validation epochs) was removed.

What was removed with it: the `/api/v1/trading/*`, `/api/v1/tickets*`,
`/api/v1/controls/trading*`, `/api/v1/controls/standing-paper*` and
`/api/v1/paper-service/*` routes; the `startup-grant`, `capture`, `broker-boundary`,
`scanner`, `observer`, `doctor`, `supervisor`, `wake-supervisor` and `executor` roles in
`ops/portable/runtime.py` (only `api` and `orb-worker` remain); the `strategy-worker`
compose service; and the `MOMENTUM_*`, `ALT_MOM_SCAN_ARCHIVE`, standing/validation/pilot
settings in `app/config.py` and `.env.example`.

---

## Shared infrastructure

The FastAPI app (`app/main.py`) also serves the household, accounts, employer-plan,
research-replay, chat, market, live and intelligence-export routes. These are not
strategy code.
