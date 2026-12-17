# Strategy Inventory

This repo contains one trading strategy: **ALT-ORB-01**.

---

## ALT-ORB-01 — Opening Range Breakout (ACTIVE)

**Status:** Autonomous paper trading, runs every market day.  
**Code:** `app/orb_*.py`  
**Worker:** `orb_worker.py` → deployed as `orb-worker` pod  
**Authorization:** `ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true`  
**Catalog:** `app/services/strategy_catalog.py` (the only registered version, `ALT-ORB-01.1.0.0`)  
**Docs:** `docs/` — architecture, module-map, data-model, runbook, testing-guide  

Deployed by `ansible/deploy.yml`.

---

## ALT-MOM-01 — Momentum Breakout (REMOVED 2026-12-17)

ALT-MOM-01 was a swing-style end-of-day momentum strategy. It was never part of the
ALT-ORB-01 deployment, and its code was removed from this repo on 2026-12-17. The
workers, services, routers, scripts, tests and docs are in git history: `604b43c` is
the last commit that has all of them (for example `git show 604b43c:app/momentum_worker.py`).

What was kept on purpose:

- **Database tables.** No migration was written and nothing was dropped. The ALT-MOM-era
  tables (momentum, standing, validation, pilot, ticket and similar) and their data are
  still in PostgreSQL. `migrations/` is unchanged and the `setup_db.py` expected schema
  version is unchanged.
- **ORM models.** `app/models/*` is unchanged, including the ALT-MOM-era modules
  (`momentum.py`, `momentum_risk.py`, `momentum_worker.py`, `native_ledger.py`,
  `ranked_opening.py`, `ticket.py`, `strategy.py`, ...). They are only table definitions
  now. Keeping them means `alembic revision --autogenerate` does not propose dropping
  those tables. Dropping the tables needs a separate, explicitly approved migration.
- **SQL grant files** that `ops/portable/init-db.sql` names (`scripts/standing_control_acl.sql`,
  `scripts/standing_executor_acl.sql`, `scripts/validation_once_acl.sql`,
  `scripts/protected_legacy_acl.sql`), and `ops/portable/fence.sql` / `observer.sql` /
  `scanner.sql`, which migrations, deploy manifests and ORB code still reference.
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
