## Summary

<!-- What changed and why — not how. One paragraph. -->

---

## Testing done

<!-- Which tests were added or updated. -->

- [ ] Unit tests added/updated: `tests/surface/___`
- [ ] Integration test verified: `TEST_DATABASE_URL=... python -m pytest tests/surface/test_orb_e2e.py -v`
- [ ] Ran locally: `python -m pytest -q --ignore=tests/test_process_breakout_integration.py --ignore=tests/test_intelligence_export_integration.py -k "not (worker_and_exporter or content_digest_covers or attribution_readable)"`

---

## Schema change?

- [ ] No schema change
- [ ] Yes — migration file: `migrations/versions/XXXX_description.py`
  - [ ] `ops/portable/setup_db.py` expected schema version updated
  - [ ] `ops/portable/setup_db.py` expected schema version updated
  - [ ] DB roles granted on new tables

---

## Trading path change?

- [ ] No change to trading logic
- [ ] Yes — describe which phase is affected:
  - [ ] Tested `test_orb_e2e.py` Steps 1-7 pass with change
  - [ ] No new signals or positions will be created incorrectly
  - [ ] FK insert order preserved (signal → position → reservation → command)

---

## Session parameter threading

- [ ] Any new ORB function accepts `session: ORBSessionState | None = None`
- [ ] No bare `_sess()` calls in new function bodies — uses `sess` local variable
- [ ] New functions tested without setting the global `_session`

---

## CI checklist

- [ ] `python -m ruff check app/` — zero errors
- [ ] `python -m mypy app/orb_*.py --ignore-missing-imports` — zero errors
- [ ] `python -m pytest -q ...` — 896+ tests passing, no regressions
- [ ] CI: Migrated backend tests ✅
