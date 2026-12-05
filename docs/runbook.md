# ALT-ORB-01 Operator Runbook

For on-call engineers during market hours. This covers the most common failure modes and how to verify the system is working correctly. Jump to the section matching your symptoms.

**Market hours:** 09:30–16:00 ET Monday–Friday (exchange calendar; early closes happen ~6×/year)

---

## Quick Health Check

Run this first. Everything should come back in under 10 seconds.

```bash
# All 5 services
for svc in "alt-agi:8090/health" "api:18849/api/v1/health" "reader:18851/health"; do
  name="${svc%%:*}"; url="http://127.0.0.1:${svc#*:}"
  echo -n "$name: "; curl -sf "$url" 2>/dev/null || echo "UNREACHABLE"
done
echo ""
podman ps --format "{{.Names}}: {{.Status}}" | grep -v infra
echo ""
podman logs orb-worker-orb-worker 2>&1 | grep -v "HTTP Request" | tail -5
```

**What healthy looks like:**

| Service | Healthy response |
|---------|-----------------|
| alt-agi | `{"status":"ok","database":"ready"}` |
| api | `{"status":"UP"}` |
| reader | `{"status":"UP"}` |
| db-db | `Up N minutes (healthy)` |
| orb-worker | `Up N minutes (healthy)` |
| orb-worker log | `alpaca_connected account=PA3OGNLCU equity=...` |

---

## 1. F9 Container Restart (Most Common)

**Symptoms:** orb-worker pod restarted mid-session. Session was in progress (candidates frozen, possibly positions open).

**What happens automatically — no action needed:**

1. Worker detects `frozen_at IS NOT NULL` for today's session in DB
2. Restores `candidates`, `active_positions`, `session_entries`, `sector_sma_state` from DB
3. Reconnects IEX stream and re-arms TTL cancel tasks for SUBMITTED positions
4. Calls `_reconcile_broker_state` for every non-terminal position:
   - If entry filled → triggers `handle_fill` → stop placement
   - If entry canceled → marks CANCELED in memory
   - If still SUBMITTED → re-arms the TTL cancel timer

**Verify it worked:**

```bash
podman logs orb-worker-orb-worker 2>&1 | grep -E "session_restored|restart_stream_recreated|sector_rotation_restored|alpaca_connected" | tail -10
```

Expected output:
```
alpaca_connected account=PA3OGNLCU equity=...
session_restored session_id=<id> — skipping OR collection
session_restored candidates=6 active_positions=1 session_entries=2
sector_rotation_restored sectors_above_sma=8/11
restart_stream_recreated symbols=6
```

**If reconciliation placed a stop:**
```bash
podman logs orb-worker-orb-worker 2>&1 | grep "stop_placed\|protection\|bracket_legs"
```

---

## 2. Orphan Position (Position at Broker, No DB Record)

**Symptoms:** Alpaca paper account holds shares; `GET /api/v1/live/positions` shows `"is_orb_position": false`.

**What happens automatically at next session start:**

`_close_prior_session_residuals` runs at session startup before OR collection. It:
1. Queries all positions from the orb-worker's scope that are not CLOSED/CANCELED/REJECTED in DB
2. Checks the Alpaca account for any positions with no DB record (true orphans)
3. Submits market EXIT orders for orphans via `executor.submit_exit`

**To verify it was handled:**

```bash
# After Monday session starts (~08:30 ET):
podman logs orb-worker-orb-worker 2>&1 | grep "orphan\|residual"
```

Expected: `orphan_position_closed symbol=AMZN qty=74`

**If it fails (broker rejects the exit):**

```bash
podman logs orb-worker-orb-worker 2>&1 | grep "orphan_position_close_failed"
```

If so, manually close via Alpaca Paper dashboard. The DB won't have a record so the system won't double-sell.

---

## 3. Stop Placement 403 Storm

**Symptoms:** Repeated `emergency_close_failed symbol=XYZ err=Client error '403 Forbidden'` in logs within seconds of an entry fill.

**Root cause (historical, should not recur):**
Bracket stop legs are in `"held"` status briefly after entry fills. Old code didn't recognize `"held"` as an active stop, triggering a redundant new stop → Alpaca 403.

**Current code fix:** `has_active_stop` recognizes `"held"`, `"pending_replace"`, and `"accepted_for_bidding"` statuses. Verify it's running:

```bash
podman exec orb-worker-orb-worker python -c "
import inspect, app.orb_fills as f
src = inspect.getsource(f._accumulate_fill_data)
print('held fix present:', 'held' in src)
print('pending_replace fix present:', 'pending_replace' in src)
"
```

**If 403 storm is still happening with the patched code:**

1. Check Alpaca API key expiry — 403 from `/v2/orders` can mean expired keys
2. Check account buying power (equity near zero → all orders rejected)
3. Check if the bracket OCA group was manually interfered with in the Alpaca dashboard

**Immediate mitigation:** The bracket stop leg will fill when price reaches the stop level even without the new stop. The 403 storm is noisy but the position is still protected by the bracket.

---

## 4. Daily Loss Limit Triggered

**Symptoms:** New entries are blocked despite breakout signals. Log shows `signal_rejected reason=DAILY_LOSS_LIMIT`.

**What happened:** `sess.realized_pnl` dropped below the configured `ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD` threshold (or the equivalent in-session loss).

**To verify:**

```bash
podman logs orb-worker-orb-worker 2>&1 | grep "DAILY_LOSS_LIMIT\|signal_rejected" | tail -5
# Also check cumulative P&L
podman logs orb-worker-orb-worker 2>&1 | grep "session_pnl_update" | tail -3
```

**To reset:** Wait for next session. `realized_pnl` resets to `Decimal("0")` at each session start. There is no way to override mid-session by design.

**To change the threshold:** Set `ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD` in the deployment environment and redeploy.

---

## 5. DB Migration Failure (UNEXPECTED_SCHEMA)

**Symptoms:** `api` pod shows `Degraded` status. `api-setup-db` init container exited with code 1.

**Check the init container log:**

```bash
podman logs api-setup-db 2>&1 | tail -20
```

**Common output:**
```
UNEXPECTED_SCHEMA expected=0074_orb_data_retention got=0071_orb_executor_grants
```

**What it means:** `ops/portable/setup_db.py` has a hardcoded expected schema version that is out of date with the actual DB. This happens when:
- A new paper image is deployed that has newer migrations than the previous image's `setup_db.py` expected
- Or the reverse: an older image is deployed against a DB that already has newer migrations

**Fix:**

```bash
# Check actual DB version
podman run --rm --network altoguarda-paper \
  -e PGPASSWORD="<db_admin_password>" \
  postgres:16-alpine \
  psql -h db -U postgres -d observer -XAt \
  -c "SELECT version_num FROM alembic_version"

# Update setup_db.py if needed (line 125):
grep -n "UNEXPECTED_SCHEMA\|expected=" ops/portable/setup_db.py
```

The expected version in `setup_db.py` and `kube/apply.sh` must match the head migration. After changing, rebuild and redeploy the paper image.

---

## 6. orb-worker Not Starting / Stuck at Startup

**Symptoms:** `orb-worker-orb-worker` pod stuck in `starting` for >5 minutes. No `alpaca_connected` log line.

**Check logs:**

```bash
podman logs orb-worker-orb-worker 2>&1 | grep -v "HTTP Request" | head -30
```

**Common causes and fixes:**

| Log line | Cause | Fix |
|----------|-------|-----|
| `ORB_SESSION_NOT_AUTHORIZED` | `ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED` ≠ `true` | Check `altoguarda-worker-env` secret |
| `ACCOUNT_IDENTITY_MISMATCH` | `ALTOGUARDA_PAPER_ACCOUNT_ID` wrong | Verify UUID matches Alpaca Paper account |
| `alpaca_auth_failed status=401` | Invalid API key/secret | Rotate via Alpaca dashboard; update `altoguarda-worker-env` |
| `alpaca_startup_error status=429` | Rate limited at startup | Will auto-retry up to 5 times; wait 60s |
| `INSTALLATION_ID must be set` | Missing `INSTALLATION_ID` env var | Add to worker env secrets |
| No log at all | Pod not starting at all | Check `podman pod ps`; look for OOM kill or image pull failure |

**To verify credentials in the running env:**

```bash
podman exec orb-worker-orb-worker python -c "
from app.config import settings
print('account_id:', settings.ALTOGUARDA_PAPER_ACCOUNT_ID[:8] + '...')
print('autonomous:', settings.ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED)
print('installation_id:', settings.INSTALLATION_ID)
print('alpaca_key set:', bool(settings.ALPACA_KEY_ID))
"
```

---

## 7. orb-worker Sleeping Too Long

**Symptoms:** Worker logged `session_complete` but `worker-status` API shows `next_event_at` as a weekend/holiday date.

**This is a display-only issue.** The orb-worker uses the Alpaca exchange calendar for actual sleep duration. The API's `next_event_at` is computed from `pandas_market_calendars` and correctly skips weekends/holidays.

**To verify the actual wakeup time:**

```bash
podman exec orb-worker-orb-worker python -c "
import asyncio
from app.execution.alpaca import AlpacaExecutor
from datetime import datetime, UTC

async def check():
    async with AlpacaExecutor() as ex:
        next_open = await ex.get_next_market_open(datetime.now(UTC))
        print('Next market open (UTC):', next_open)
        print('Worker wakes 1h before:', next_open.strftime('%a %Y-%m-%d %H:%M ET'))

asyncio.run(check())
"
```

---

## 8. Key Log Lines Reference

| Log message | Phase | Meaning |
|-------------|-------|---------|
| `orb_worker_start version=...` | Startup | Worker process booting |
| `alpaca_connected account=... equity=...` | Startup | Alpaca API working, account identity confirmed |
| `prior_session_residuals found=N` | Startup | Orphan cleanup running |
| `market_closed date=... sleeping Xs` | Startup | Weekend or holiday; sleeping until next open |
| `session_restored session_id=...` | Startup | F9 restart — resuming existing session from DB |
| `premarket_scan: fetched N candidates` | Pre-market | TradingView scan retrieved |
| `universe_from_scan: built N candidates` | Pre-market | Scan filtered to trading universe |
| `etf_floor_added symbols=['QQQ','SPY']` | Pre-market | ETF floor candidates appended |
| `or_window_open` | 09:30 ET | OR collection begins |
| `or_window_closed — finalizing` | 09:35 ET | OR collection ends, finalization starts |
| `candidates_finalized count=N` | 09:35 ET | N symbols frozen as candidates |
| `canonical_snap_id=...` | 09:35 ET | Intelligence snapshot ID computed |
| `intel_tiers_fetched approved=N doubtful=M unranked=K` | Post-freeze | alt-agi intelligence gate loaded |
| `intel_tier_refresh: re-fetching tiers` | 09:39 ET | 4-min delayed refresh (pipeline now complete) |
| `sector_rotation_state sectors_above_sma=N/M` | 09:35 ET | Sector filter state |
| `confirmation_pending symbol=XYZ` | Entry window | 60s confirmation timer started |
| `confirmation_passed symbol=XYZ` | Entry window | Price still above OR high after 60s |
| `confirmation_failed symbol=XYZ` | Entry window | False breakout — price retreated |
| `intel_gate_blocked sym=XYZ tier=doubtful` | Entry window | alt-agi blocked entry |
| `order_submitted symbol=XYZ qty=N ... [bracket]` | Entry window | Bracket order sent to Alpaca |
| `bracket_legs_recorded symbol=XYZ stop=... target=...` | Entry window | Broker stop/target leg IDs recorded |
| `position_closed symbol=XYZ qty=N pnl=...` | Any | Trade completed; P&L recorded |
| `breakeven_trigger symbol=XYZ` | Monitoring | 1R profit reached; moving stop to entry |
| `entry_window_closed` | 15:00 ET | No new entries after this point |
| `eod_liquidation_start` | 15:45 ET | EOD exit phase begins |
| `eod_exit_submitted symbol=XYZ qty=N` | 15:45 ET | Market exit order sent |
| `orb_session_summary date=... entries_attempted=N` | Post-close | Session stats |
| `session_complete — sleeping Xs until next pre-market` | Post-close | Day complete; sleeping until next trading day |

---

## 9. Teardown and Redeploy

**Normal redeploy (data preserved):**

```bash
bash kube/apply.sh --down
bash kube/apply.sh
```

The DB volume (`altoguarda-paper-data`) is preserved. The next session on the restored DB will find the existing frozen session and use F9 restart path.

**Fresh database (nuclear option — loses all trading history):**

```bash
bash kube/apply.sh --down
podman volume rm altoguarda-paper-data  # DESTROYS ALL TRADING DATA
bash kube/apply.sh
```

Only do this if the DB is corrupted or you explicitly want a clean slate. All ORB sessions, positions, and P&L history is gone.

**To deploy a specific paper image:**

```bash
PAPER_IMAGE="ghcr.io/rrbanda/alt-backend-paper@sha256:<digest>" bash kube/apply.sh
```

**To trigger a new paper image build from current main:**

```bash
date > .github/paper-release-request
git add .github/paper-release-request && git commit -m "ci: request paper release" && git push
# Wait ~10 minutes for paper-release-signer CI to complete
# Then redeploy
bash kube/apply.sh --down && bash kube/apply.sh
```

---

## 10. Diagnostic SQL Queries

Connect to the DB via the running postgres pod:

```bash
DB_PASS=$(podman secret inspect --showsecret alpharadar-basic-observe-postgres-password \
  --format '{{.SecretData}}' 2>/dev/null | tr -d '\n')
alias psql-orb='podman run --rm --network altoguarda-paper \
  -e PGPASSWORD="$DB_PASS" postgres:16-alpine \
  psql -h db -U postgres -d observer -P pager=off'
```

**Today's session:**
```sql
SELECT id, session, scope, universe_count, candidate_count,
       frozen_at IS NOT NULL AS frozen, session_stats
FROM orb_sessions
WHERE session = CURRENT_DATE
ORDER BY created_at DESC LIMIT 1;
```

**All positions for today:**
```sql
SELECT p.symbol, p.state, p.actual_quantity, p.actual_avg_entry,
       p.actual_stop_price, p.realized_pnl_usd,
       p.submitted_at::time, p.filled_at::time, p.closed_at::time
FROM orb_positions p
JOIN orb_sessions s ON p.session_id = s.id
WHERE s.session = CURRENT_DATE
ORDER BY p.submitted_at;
```

**Active (non-terminal) positions:**
```sql
SELECT p.symbol, p.state, p.actual_quantity, p.actual_avg_entry,
       p.actual_stop_price, p.broker_order_id, p.stop_order_id
FROM orb_positions p
JOIN orb_sessions s ON p.session_id = s.id
WHERE s.session = CURRENT_DATE
  AND p.state NOT IN ('CLOSED', 'CANCELED', 'REJECTED');
```

**Session P&L summary:**
```sql
SELECT
  COUNT(*) FILTER (WHERE state NOT IN ('CANDIDATE')) AS attempted,
  COUNT(*) FILTER (WHERE state IN ('PROTECTED','EXITING','CLOSED')) AS filled,
  COUNT(*) FILTER (WHERE state = 'CLOSED' AND realized_pnl_usd < 0) AS stopped,
  COUNT(*) FILTER (WHERE state = 'CLOSED' AND realized_pnl_usd > 0) AS winners,
  ROUND(SUM(realized_pnl_usd) FILTER (WHERE state = 'CLOSED'), 2) AS realized_pnl
FROM orb_positions p
JOIN orb_sessions s ON p.session_id = s.id
WHERE s.session = CURRENT_DATE;
```

**All signals (accepted + rejected) for today:**
```sql
SELECT symbol, decision, rejection_reason, trigger_time::time, trigger_price
FROM orb_signals sig
JOIN orb_sessions s ON sig.session_id = s.id
WHERE s.session = CURRENT_DATE
ORDER BY trigger_time;
```

**Intelligence attribution for today:**
```sql
SELECT symbol, intelligence_tier, consumption_result,
       baseline_quantity, actual_quantity, decision_timestamp::time
FROM orb_decision_attribution a
JOIN orb_sessions s ON a.session_id = s.id
WHERE s.session = CURRENT_DATE
ORDER BY decision_timestamp;
```

**Commands for a specific position (replace <pid>):**
```sql
SELECT command_type, payload->>'broker_order_id' AS broker_id,
       submitted_at::time, terminal_state
FROM orb_commands
WHERE position_id = '<pid>'
ORDER BY submitted_at;
```

**DB retention status:**
```sql
SELECT * FROM orb_retention_summary;
-- To archive sessions older than 90 days:
-- SELECT * FROM orb_archive_old_sessions(90);
```
