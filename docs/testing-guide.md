# Testing Guide

This document explains the test architecture, how to run each tier, the standard mock patterns, and how to add new tests correctly.

---

## Two-tier test architecture

The test suite is split into two tiers with deliberately different requirements. Understanding the boundary prevents wasted debugging time.

### Tier 1 — Unit tests (no external services)

**Location:** `tests/surface/`, `tests/research/`, `tests/platform/`, `tests/risk/`, `tests/book/`, `tests/plan/`, top-level `tests/test_*.py`

**Runs in:** < 15 seconds on any developer machine. No database, no Alpaca, no Docker.

**What they test:** Correctness of individual functions using mocked DB sessions and mocked executors. This is the tier you work in day-to-day. CI runs this tier on every push.

```bash
# Standard unit test run (matches CI exactly)
python -m pytest -q \
  --ignore=tests/test_process_breakout_integration.py \
  --ignore=tests/test_intelligence_export_integration.py \
  -k "not (worker_and_exporter or content_digest_covers or attribution_readable)"
```

### Tier 2 — Integration tests (require PostgreSQL)

**Location:** `tests/surface/test_orb_e2e.py`, `tests/surface/test_orb_worker.py`, `tests/surface/test_bracket_integration.py`

**Runs in:** 3–10 minutes. Requires a real PostgreSQL instance with CREATEDB privilege.

**What they test:** Multi-step trading flows against a real database — OR collection writes, FK ordering, fill state machine, EOD ledger consistency.

```bash
# Set the database URL first
export TEST_DATABASE_URL=postgresql+asyncpg://ci:ci@localhost:5432/backend_test

# Run the 7-step E2E test
python -m pytest tests/surface/test_orb_e2e.py -v

# Or run all integration tests
python -m pytest tests/surface/ -v
```

**CI provides PostgreSQL automatically** via the `services:` block in `backend-tests.yml`. Local integration testing requires running `podman-compose -f compose.dev.yaml up -d` first.

---

## The `engine` and `db` fixtures (conftest.py)

The database fixtures implement an important safety pattern: they **refuse to touch any configured database** and always create an isolated throwaway database.

```python
# conftest.py — what happens when you use the `db` fixture
@pytest_asyncio.fixture
async def engine():
    raw = os.getenv("TEST_DATABASE_URL")
    if not raw:
        pytest.skip("Set TEST_DATABASE_URL to ...")   # skips gracefully
    url = make_url(raw)
    # Safety guard: refuse if URL looks like a real configured DB
    if (url.drivername != "postgresql+asyncpg"
            or url.host not in {"localhost", "127.0.0.1", "::1"}
            or not (url.database or "").endswith("_test")   # ← must end with _test
            or url.query):
        pytest.fail("Refusing unqualified TEST_DATABASE_URL")
    # Create a UUID-named temporary database
    name = "alt_test_" + uuid.uuid4().hex
    # Run alembic upgrade head on the new database
    # Yield the engine — test runs
    # Drop the temporary database in finally block
```

**Why `_test` suffix is enforced:** This prevents accidentally pointing `TEST_DATABASE_URL` at a production or staging database. The fixture will `pytest.fail()` immediately rather than silently corrupting data.

**Each test run gets an isolated database.** Two test runs in parallel are safe. The fixture tears down (drops the temp database) even if the test fails.

The `db` fixture is just a session from the engine:

```python
@pytest_asyncio.fixture
async def db(engine):
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
```

Fixtures that require `db` are **automatically skipped** when `TEST_DATABASE_URL` is not set. You will see `s` (skipped) in the output, not failures.

---

## Mock patterns

### Mocking the database session factory

Many ORB functions call `_sessions()` or `_sessions.begin()` to get a DB session. After the module split, `_sessions` is imported independently by multiple modules. You must patch **every module** that uses it, not just `app.orb_worker`.

```python
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

class _TestSessionFactory:
    """Mimics SQLAlchemy async_sessionmaker.
    
    Supports both _sessions() (context manager call) and _sessions.begin()
    (transaction context manager).
    """
    def __call__(self):
        return self._ctx()

    def begin(self):
        return self._ctx()

    @asynccontextmanager
    async def _ctx(self):
        yield db  # `db` is the pytest fixture session

factory = _TestSessionFactory()

# After the module split, patch ALL modules that hold their own _sessions import:
with patch("app.orb_worker._sessions", factory), \
     patch("app.orb_monitor._sessions", factory), \
     patch("app.orb_fills._sessions", factory), \
     patch("app.orb_stops._sessions", factory):
    await reconcile_position(pid, mock_executor)
```

**Common mistake:** Patching only `app.orb_worker._sessions` while `reconcile_position` now pulls its DB session from `app.orb_fills`. Missing patches produce `OperationalError: password authentication failed` because the unpatched module uses the real connection string from `app/config.py`.

### Mocking the session global

The `_session` module-level variable in `orb_worker.py` holds the active `ORBSessionState`. Mock it to avoid the `assert _session is not None` guard:

```python
from app.execution.intents import ORBSessionState
from datetime import date
from unittest.mock import patch

mock_session = ORBSessionState(session_id="test-session", session_date=date.today())
mock_session.active_positions["pid-123"] = ...  # populate as needed

with patch("app.orb_worker._session", mock_session):
    await my_function(executor, session=mock_session)
```

### Mocking the executor

```python
from unittest.mock import AsyncMock, MagicMock

mock_executor = AsyncMock()

# Assert something was not called
mock_executor.submit_stop.assert_not_called()

# Return a specific value
mock_order_state = MagicMock()
mock_order_state.status = "new"
mock_order_state.filled_qty = 0
mock_order_state.avg_price = Decimal("0")
mock_order_state.broker_order_id = "stop-abc"
mock_executor.get_order_state = AsyncMock(return_value=mock_order_state)
```

### Full unit test template

```python
import pytest
from decimal import Decimal
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch
from contextlib import asynccontextmanager

from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState


def _make_session(positions=None):
    s = ORBSessionState(session_id="test", session_date=date.today())
    if positions:
        s.active_positions.update(positions)
    return s


class _TestSessionFactory:
    def __call__(self): return self._ctx()
    def begin(self): return self._ctx()

    @asynccontextmanager
    async def _ctx(self):
        yield db  # replace with your mock db or the pytest `db` fixture


@pytest.mark.asyncio
async def test_my_function_does_the_right_thing():
    """Clear description of what invariant is being tested."""
    from app.orb_monitor import reconcile_position  # import inside test for clarity

    session = _make_session()
    mock_executor = AsyncMock()
    factory = _TestSessionFactory()

    with patch("app.orb_worker._session", session), \
         patch("app.orb_monitor._sessions", factory), \
         patch("app.orb_fills._sessions", factory):
        await reconcile_position("some-pid", mock_executor, session=session)

    mock_executor.submit_stop.assert_not_called()
```

---

## The 7-step E2E test

`tests/surface/test_orb_e2e.py` tests the complete ORB session lifecycle against a real database. Each step builds on the previous one's DB state. All 7 must pass together.

| Step | Test name | What it verifies |
|------|-----------|-----------------|
| 1 | `test_step1_or_finalization_produces_candidates` | `finalize_candidates()` with RVOL data writes `orb_opening_ranges` rows and returns a ranked candidate list. No candidate, no session — this is the gating check. |
| 2 | `test_step2_breakout_persisted_in_fk_order` | A breakout signal inserts rows in FK dependency order: `orb_signals` → `orb_positions` → `orb_reservations` → `orb_commands`. Reversing the order violates FK constraints. |
| 3 | `test_step3_complete_fill_produces_stop` | After an entry order fills, `reconcile_position` detects `remaining_shares > 0` and calls `submit_stop`. Verifies the stop placement is triggered by fill data, not planned quantity. |
| 4 | `test_step4_duplicate_signal_rejected` | A second breakout signal for the same symbol returns without submitting an order because `symbol in sess.session_entries`. |
| 5 | `test_step5_reservation_state_machine` | The `orb_reservations` row transitions PENDING → RELEASED when the position closes. Capital is freed for the next trade. |
| 6 | `test_step6_eod_uses_actual_quantity` | `eod_liquidation` queries `actual_quantity` from the DB for the sell order size, never `planned_quantity`. Guards against selling more shares than actually held. |
| 7 | `test_step7_db_ledger_consistency_after_session` | After a complete session, every `orb_positions` row in CLOSED state has a matching `orb_reservations` row in RELEASED state. No capital is permanently locked. |

Run all 7 together:

```bash
TEST_DATABASE_URL=... python -m pytest tests/surface/test_orb_e2e.py -v
```

---

## Source-inspection tests

Some tests use `inspect.getsource()` to verify behavioral invariants that are hard to test through execution alone — for example, that `_cancel_if_unfilled` calls `cancel_order` (a DELETE) before polling order state (a GET), not after. These tests document contract requirements that the compiler cannot enforce.

**After a refactor** that extracts a helper function, the source-inspection test must be updated to combine the sources of both the wrapper and the helper:

```python
# ❌ Breaks after extracting _poll_cancel_until_terminal from _cancel_if_unfilled
def test_cancel_does_rest_get_after_delete():
    import inspect, app.orb_entry as e
    src = inspect.getsource(e._cancel_if_unfilled)
    assert "get_order_state" in src   # FAILS — logic moved to helper

# ✅ Correct after extraction
def test_cancel_does_rest_get_after_delete():
    import inspect, app.orb_entry as e
    cancel_src = inspect.getsource(e._cancel_if_unfilled)
    poll_src   = inspect.getsource(e._poll_cancel_until_terminal)
    combined   = cancel_src + poll_src
    assert "cancel_order"   in combined
    assert "get_order_state" in combined
```

**Similarly for functions that moved modules** — update the import path in the test:

```python
# ❌ Stale after module split
from app.orb_worker import eod_liquidation

# ✅ Canonical location after Phase 3 split
from app.orb_eod import eod_liquidation
```

---

## Running tests fast

```bash
# Stop on first failure — useful during red-green-refactor
python -m pytest tests/surface/ -x -q --tb=short

# Run only a specific test file
python -m pytest tests/surface/test_reconcile_eod.py -v

# Run tests matching a keyword
python -m pytest -k "breakeven" -v

# Show coverage for ORB modules
python -m pytest tests/surface/ -q \
  --cov=app/orb_worker --cov=app/orb_monitor --cov=app/orb_entry \
  --cov-report=term-missing
```

---

## `asyncio_mode = "auto"` explained

`pyproject.toml` sets `asyncio_mode = "auto"`, which means `pytest-asyncio` automatically wraps every `async def test_*` function in an event loop. You do **not** need `@pytest.mark.asyncio` on individual tests.

The tradeoff: all async test functions in a module share the same event loop scope (function scope by default). Tests that create asyncio tasks must ensure those tasks complete or are cancelled before the test returns, or they will leak into the next test. Use `asyncio.create_task(...)` and `await task` explicitly in tests that verify task-level behavior.

---

## Coverage

Coverage is measured over the 15 ORB trading modules. The threshold is 60% (measured over the full maintained codebase):

```bash
python -m pytest -q --cov=app --cov-report=term-missing --cov-fail-under=60
```

A few legacy modules with no active tests (for example `app/standing_read_api.py`, `app/services/wealth_decisions.py`) are excluded from measurement via `pyproject.toml` omit patterns.

When adding new ORB functionality, aim for 80%+ coverage on the new code. The CI will catch regressions below the 60% floor.
