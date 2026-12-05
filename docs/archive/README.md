# docs/archive

Historical documentation for code and procedures that are no longer active in the current deployment.

## alt-mom-01/

Documentation for the **ALT-MOM-01** momentum breakout strategy.

ALT-MOM-01 is not deployed. Its code is present in `app/momentum_worker.py` and related modules but all execution flags default to `False`. See `STRATEGIES.md` at the repo root for the full inventory.

Includes: strategy specification, release procedures, operational runbooks for the momentum deployment, standing paper window, validation worker procedures.

## operations/

Legacy operational documents from earlier deployment iterations using `compose.paper.yaml` and `podman-compose`. The current deployment uses `kube/apply.sh` and `podman kube play` instead.

Includes: AR-002/003/004 release procedures, Alpaca Paper backend setup guides, desk acceptance tests, production Podman stack references.

---

These documents are preserved for historical context. For current deployment: see `ops/DEPLOYMENT.md` and `kube/README.md`.
