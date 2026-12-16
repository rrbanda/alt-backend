# Strategy Inventory

This repo contains two independent trading strategies. Only one is active.

---

## ALT-ORB-01 — Opening Range Breakout (ACTIVE)

**Status:** Autonomous paper trading, runs every market day.  
**Code:** `app/orb_*.py` (15 modules)  
**Worker:** `orb_worker.py` → deployed as `orb-worker` pod  
**Authorization:** `ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true`  
**Docs:** `docs/` — architecture, module-map, data-model, runbook, testing-guide  

This is the only strategy deployed (by `ansible/deploy.yml`). All ORB code shares no imports with ALT-MOM-01.

---

## ALT-MOM-01 — Momentum Breakout (INACTIVE)

**Status:** Code present, all execution flags disabled (False by default).  
**Not deployed** — not in any `kube/` YAML or compose file.  
**Code:** `app/momentum_worker.py`, `app/validation_worker.py`, `app/strategy_worker.py`, `app/standing_read_api.py`, `app/services/momentum_*.py`, `app/research/alt_mom.py`, `app/brokers/momentum_*.py`  
**Activation flags** (all default False):
  - `MOMENTUM_PAPER_AUTO`
  - `MOMENTUM_STANDING_PAPER`
  - `MOMENTUM_VALIDATION_WORKER`

**Docs:** `docs/archive/alt-mom-01/` — strategy description, release history, operational procedures  

ALT-MOM-01 is a swing-style end-of-day momentum strategy. It runs at 09:45 ET the following morning after a close-time scan. It is not part of the current paper trading deployment and has no interaction with ALT-ORB-01 code.

---

## Shared infrastructure

Both strategies share:
- PostgreSQL database (separate table namespaces: `orb_*` vs momentum tables)
- FastAPI app (`app/main.py`) — both strategies' routers are mounted
- `app/config.py` — both strategies' config vars are present
- `app/execution/` — `Executor` protocol used by both
- `app/services/strategy_catalog.py` — both strategies registered for version validation

Shared code does **not** mean shared execution — the two strategies run in separate workers with separate DB tables and separate authorization gates.
