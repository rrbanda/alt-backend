# WP-1 backend task map

This directory is the implementation handoff for AlphaRadar backend work. It contains a contract extract, a conflict register, and draft issue bodies WP01–WP08.

Application code is not authorized. See [HOLD.md](HOLD.md).

## Pins observed on 2026-11-18

| Repository | Remote | Commit | Branch |
|---|---|---|---|
| alpharadar-intelligence | `https://github.com/rrbanda/alpharadar-intelligence.git` | `c2e98316a9ac690e0ee367f73cd7978efa6066a2` | `docs/wp1-pre-coding-handoff` |
| alt-backend | `https://github.com/rrbanda/alt-backend.git` | `2196c8b33d4a63bfb279425fc5930a5976fcf0b9` | `main` |

The intelligence working tree was dirty when these packets were written. Commit `c2e98316` does not by itself designate this repository. These uncommitted edits do:

- `docs/04-delivery/pre-coding-start-gate.md`
- `docs/04-delivery/release-evidence.md`
- `docs/04-delivery/working-product-baseline.md`
- `docs/00-product/open-decisions.md` (DEC-20 Strategy Watchlist clarification)
- `skills/implementation/be-stack/SKILL.md`
- `skills/implementation/be-backend/SKILL.md`
- `specs/AR-001-discovery.md`
- `specs/AR-007-product-entry.md`

The baseline also names ancestor `6d493681c0fff6e9a55b415b2c265a040fe8b80b` as the WP-1 base revision. A remote coding agent needs a committed intelligence revision that contains the backend-target designation, AR-007, both journeys, the contracts, the acceptance oracle, and the skills. A local dirty tree is not that pin.

`alt-backend` at `2196c8b` contains `README.md` and `LICENSE` only. These documents are the task map. They are not E01 build evidence.

## Read next

1. [HOLD.md](HOLD.md)
2. [contract-extract.md](contract-extract.md)
3. [conflict-register.md](conflict-register.md)
4. Issue bodies in [issues/](issues/)

Issue order when the owner releases the hold: WP01, then WP02. WP04 research fixtures may be specified before WP01. They do not place orders. WP03 follows WP02. WP05 follows WP02 and, for an actionable strategy ticket, WP04. WP06 follows WP05. WP08 follows WP01 and the capability being released.
