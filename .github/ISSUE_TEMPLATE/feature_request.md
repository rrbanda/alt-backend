---
name: Feature request
about: A new trading behaviour, API endpoint, or operational capability
labels: enhancement
assignees: ''
---

## Trading rationale

What paper, rule, or operational need motivates this feature?

- [ ] Academic paper citation: 
- [ ] Operational gap (crash recovery, monitoring, etc.): 
- [ ] Strategy parameter tuning: 
- [ ] Other: 

---

## Proposed behaviour

Describe precisely what should happen. Include:
- Which signal or event triggers it
- What action is taken
- What DB state changes
- What the user/operator observes

---

## Which module(s) would change

Refer to the [module map](../docs/module-map.md) to identify ownership:

- [ ] `orb_entry.py` / `orb_signal.py` — entry logic or validation
- [ ] `orb_stops.py` — stop protection or breakeven
- [ ] `orb_fills.py` / `orb_monitor.py` — fill handling or reconciliation
- [ ] `orb_session.py` / `orb_or_collection.py` — session or OR collection
- [ ] `orb_scan.py` / `orb_universe.py` — universe construction
- [ ] `orb_eod.py` / `orb_cleanup.py` — EOD or cleanup
- [ ] `app/routers/live.py` — API endpoint
- [ ] DB schema change (new migration required)
- [ ] Other: 

---

## Risk to existing behaviour

Which of the 7 E2E test steps could this affect?

- [ ] Step 1: OR finalization produces candidates
- [ ] Step 2: Breakout signal persisted in FK order
- [ ] Step 3: Fill produces stop placement
- [ ] Step 4: Duplicate signal rejected
- [ ] Step 5: Reservation state machine
- [ ] Step 6: EOD uses actual_quantity
- [ ] Step 7: DB ledger consistency

Describe the risk: 

---

## Acceptance criteria

- [ ] 
- [ ] 
- [ ] `python -m pytest tests/surface/test_orb_e2e.py -v` passes all 7 steps
- [ ] New behaviour has a unit test in `tests/surface/`
