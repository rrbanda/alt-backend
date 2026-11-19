# Pre-coding hold

**Disposition: HOLD application coding.**

Source: `alpharadar-intelligence` `docs/04-delivery/pre-coding-start-gate.md` and `docs/04-delivery/working-product-baseline.md`. Those documents do not authorize application coding. A design review, a task map, or a bot opening a branch does not release this hold.

## Still required before the first application change

1. Owner records Q1–Q5 from the baseline. For each: decision, affected capability, approved terms or explicit deferral, owner, and date. Until then the recommended policy is not approved.
2. Owner releases the hold for one named issue. The first named issue is WP01.
3. Both repositories are pinned at committed SHAs that a clean checkout can fetch. The 2026-11-18 intelligence working tree is not that pin. See [README.md](README.md).
4. The issue packet lists permitted paths, principals, negative cases, expected output, and the platform command. WP01 must create that command. No packet may claim the suite already passes.

## What this hold allows

Writing this task map. Drafting issue bodies. Recording conflicts and leaving them for the owner.

## What this hold forbids

Application modules, migrations, Docker build changes, broker calls, mode switches, credentials, and treating a fixture as E01–E09.

GitHub issues were not opened. Each body in `issues/` is the text to file later, one issue and one PR, after the hold is released for that issue.

## Owner approvals still needed

| Item | Needed before |
|---|---|
| Release hold for WP01 | Any file under `app/`, `migrations/`, `tests/`, or `pyproject.toml` |
| Q1 | Live writes, multi-leg gateway baskets, discretionary emergency liquidation |
| Q2 | Strategy freeze, ATR seed, cost model, regime version, treating beta as correlation |
| Q3 | Preset allocation weights, proactive uninvested-cash findings, inferred targets |
| Q4 | Public enrollment, multi-client operation, enterprise deployment |
| Q5 | Actionable tickets on inputs or adapters whose freshness and entitlement are unset |
| E01 | Any claim that an endpoint or the stack is implemented |
| E02, E03 | `PAPER_ELIGIBLE` and validated PEAD signals |
| E04, E05 | Operational paper or live broker claims |
| E06 | Signer and gateway acceptance |
| E07 | Claim of a supported production account or paycheck workflow |
| E08 | Production readiness |
| E09 | External or commercial launch |
