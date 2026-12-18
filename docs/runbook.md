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
podman logs orb-worker-orb-worker 2>&1 | grep "stop_placed\|protection\|oto_stop_leg"
```

---

## 2. Orphan Position (Position at Broker, No DB Record)

**Symptoms:** Alpaca paper account holds shares; `GET /api/v1/live/positions` shows `"is_orb_position": false`.

**What happens automatically at next session start:**

`_close_prior_session_residuals` runs at session startup before OR collection. It:
1. Queries all positions from the orb-worker's scope that are not CLOSED/CANCELED/REJECTED in DB
2. Checks the Alpaca account for positions in symbols ORB traded in the last 10 days whose ORB rows are all terminal
3. Submits market EXIT orders for those (buy-to-cover for shorts). Symbols ORB never traded are left alone.

During the session the risk monitor repeats a narrower version every 3 minutes (`sweep_*` log lines): for symbols ORB traded today it cancels open orders whose position is terminal, closes leftover shares or shorts (one attempt per symbol), and reconciles DB-active positions the broker no longer holds.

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

**403 handling now:** the broker message is classified. "insufficient qty" (shares held by another working sell, usually bracket legs) re-reconciles up to 3 times, then escalates to emergency close. A "halted" rejection marks the symbol halted and waits. Any other 403 escalates to emergency close immediately. Look for `stop_submit_forbidden ... reason=`.

---

## 4. Daily Loss Limit Triggered

**Symptoms:** New entries are blocked and open ORB positions were liquidated. Log shows `session_flatten reason=DAILY_LOSS_LIMIT_FLATTEN` and later `signal_rejected reason=DAILY_LOSS_LIMIT_FLATTEN`.

**What happened:** realized P&L plus broker-reported unrealized P&L on open ORB positions reached `-ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD` (default 500). The risk monitor checks every 15 s; on breach it blocks entries for the rest of the session and runs the EOD liquidation path. It re-runs liquidation at most every 60 s while ORB exposure remains.

**To verify:**

```bash
podman logs orb-worker-orb-worker 2>&1 | grep "DAILY_LOSS_LIMIT\|signal_rejected" | tail -5
# Also check cumulative P&L
podman logs orb-worker-orb-worker 2>&1 | grep "session_pnl_update" | tail -3
```

**To reset:** Wait for next session. `realized_pnl` resets to `Decimal("0")` at each session start. There is no way to override mid-session by design.

**To change the threshold:** Set `ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD` in the deployment environment and redeploy.

---

## 4a. Kill Switch (stop trading now)

One row in `orb_controls`, read before every entry order (cached ≤2 s) and every 15 s by the risk monitor. Protective stops and exits are never blocked.

```sql
-- Stop new entries (existing positions keep their stops and exit at EOD)
UPDATE orb_controls SET entries_halted=true, reason='why', updated_by='you', updated_at=now()
 WHERE id='global';

-- Stop new entries AND liquidate all ORB positions now
UPDATE orb_controls SET flatten_requested=true, reason='why', updated_by='you', updated_at=now()
 WHERE id='global';

-- Resume (entries_halted can be lifted mid-session; a flatten blocks entries until next session)
UPDATE orb_controls SET entries_halted=false, flatten_requested=false, reason=NULL,
       updated_by='you', updated_at=now() WHERE id='global';

SELECT * FROM orb_controls;
```

Run as `postgres` or `alt_paper_control`. If the worker cannot read the table it blocks new entries (`kill_switch_read_failed`). Log lines: `signal_rejected reason=KILL_SWITCH`, `session_flatten reason=KILL_SWITCH_FLATTEN:...`.

Remember to clear `flatten_requested` before the next session, or it will block entries and flatten again on the first risk tick.

## 4a-ii. AI levers (switch off alt-agi sizing influence)

alt-agi's levers are active and reduce-only (they size down or veto; they never upsize).
See `docs/architecture.md` "AI levers". To stop them influencing entries, set in
`kube/configmap.yaml` (`altoguarda-paper-config`), run `python scripts/gen_k8s.py`, and redeploy
or restart the orb-worker. The worker reads them **at session start**, so a mid-session
change applies from the next session (or after a worker restart, which re-reads config):

| Setting | Effect |
|---|---|
| `ALT_AGI_LEVERS_ENABLED: "false"` | Kill switch: every alt-agi lever bypassed (`doubtful_sizing`, `regime_sizing`, `predicted_return_scaling`, `model_haircut`, `eligibility_exclusion`, `catalyst_veto`). SPY<SMA200 / VIX rules still apply |
| `ALT_AGI_LEVERS_DISABLED: "model_haircut,regime_sizing"` | Bypass only the listed levers |

Startup logs `alt_agi_levers enabled=... disabled=...`; an unknown id logs
`alt_agi_levers_disabled_unknown`. Per-entry effects: `orb_decision_attribution.lever_effects`.

```sql
-- Which levers changed size today
SELECT d.symbol, e->>'lever_id' AS lever, e->>'qty_before' AS before, e->>'qty_after' AS after
  FROM orb_decision_attribution d, jsonb_array_elements(d.lever_effects) e
 WHERE d.session_id = '<session_id>' AND (e->>'applied')::bool;
```

**Does each lever help?** alt-agi `GET /v1/analytics/levers` (or the MCP tool
`get_lever_registry`) shows, per lever, its observed mode and a value verdict computed
from `lever_effects` joined to realized trades. The verdict stays `COLLECTING` until there
are 20 complete sessions and 10 applied trades.

**Lever guard (nightly, never merges).** The 20:05 host job runs `backtest.cli levers-guard`.
For an alt-agi lever that is `active` with verdict `HURTS`, it opens a PR on branch
`lever-guard/<lever_id>` that adds the lever to `ALT_AGI_LEVERS_DISABLED` in
`kube/configmap.yaml` (with `generated.yaml` regenerated). The PR body carries the verdict
statistics.
- To accept: merge, then deploy after hours.
- To decline: close the PR. The guard won't re-propose that lever while a closed PR exists
  on its branch; delete the branch to re-arm it.

Rule levers (`market_regime_rule`, `risk_budget_cap`) are never touched. Log:
`~/Library/Logs/alt-backend-experiments.log` (`lever guard: verdicts {...}`).

### Skip-lever replays and regime history (nightly host job)

- The drift step (`backtest.cli drift`, about 20:05 ET) replays the last live session. For
  symbols live refused as `CATALYST_VETO:*` / `ELIGIBILITY_EXCLUDED:*` (never entered), it
  posts the simulated outcome to alt-agi (`skip-replays`). The log line is
  `drift <date> skip-lever replays: posted N item(s)`. Failures are best effort: the drift
  report is still written.
- `backtest.cli download-regime [--end YYYY-MM-DD]` refreshes `backtest_data/daily_regime/`
  (SPY from 2014-06 with pre-2016 closes from Yahoo, and VIXY), so the SMA200 bear flag is
  defined from the first backtest day. Re-run it after extending the bar cache.

### Regime playbooks

`RULE_MANIFEST["regime_playbooks"]` (`app/research/alt_orb.py`) is empty by default. It is
written only by a merged experiment-promotion PR (a backtest-validated playbook). At session
start, after the SPY/VIX regime check, the worker applies the first condition that holds
(`spy_below_sma200`, then `vix_stress`) to that session's entry cutoff, EOD liquidation
start and breakeven. The next session starts from the base rules again. Startup logs
`regime_playbook condition=... values=...`, and `session_stats.regime_playbook` records it.
An invalid entry logs `regime_playbook_invalid` and keeps the base rules. To remove a
playbook, delete its entry (keep the line on one line) and deploy.

## 4b. Other entry blocks

| Log reason | Meaning |
|---|---|
| `SYMBOL_HALTED` | Trading halt / LULD pause from the status stream, or a broker "halted" rejection in the last 5 min |
| `CATALYST_VETO:<reasons>` | alt-agi `catalyst_veto` lever. After the freeze, the worker polls alt-agi `/v1/market-data/catalyst-vetoes` every 60 s for candidates that have no entry yet. A symbol is vetoed for the rest of the session when its SEC filings since the previous close include a negative catalyst: `OFFERING_PRICED` (424B1/4/5), `OFFERING_REGISTERED` (S-1/F-1), `UNREGISTERED_EQUITY_SALE` (8-K 3.02), `DELISTING`, `NON_RELIANCE`, `BANKRUPTCY` or `LATE_FILING`. Fail-open: no veto when alt-agi or EDGAR is unavailable (`session_stats.catalyst_veto.errors`). Off with `ALT_AGI_LEVERS_DISABLED=catalyst_veto` |
| `ELIGIBILITY_EXCLUDED:<reasons>` | alt-agi `eligibility_exclusion` lever: the symbol is excluded (e.g. `HALTED`, `SPLIT_WITHIN_2_SESSIONS`); reasons are alt-agi codes, sorted. Off with `ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS=false` or the AI lever settings in 4a-ii |
| `MAX_OPEN_POSITIONS` | `ALTOGUARDA_ORB_MAX_OPEN_POSITIONS` (default 20) non-terminal positions this session |
| `INSUFFICIENT_BUYING_POWER` | Order notional exceeds broker buying power minus RESERVED notional |
| `PDT_PROTECTION` | Equity below `ALTOGUARDA_PDT_MIN_EQUITY_USD` (25000) and 3+ day trades in 5 days, or PDT-flagged |
| `ACCOUNT_BLOCKED` | Alpaca `trading_blocked` or `account_blocked` |
| `LAST_TRADE_UNAVAILABLE` | No IEX trade in the last 60 s at confirmation time; the breakout is not taken |
| `INVALID_QUOTE` | Same check at signal time, just before the order is built |
| `ENTRY_CUTOFF_TOO_CLOSE` | Fewer than `ENTRY_CUTOFF_MIN_TTL_SECONDS` (10 s) left before the entry cutoff (close − 30 min, early-close aware); the entry is not submitted. Entries that are submitted have their unfilled-cancel TTL capped so they cancel by the cutoff (log `entry_ttl_capped_at_cutoff`) |
| `RISK_DATA_STALE` | The broker positions read behind unrealized P&L has failed for > 60 s. Blocks entries only while the session holds an open position (any non-terminal state); when flat, unrealized P&L is 0 and entries continue. Realized P&L, the loss limit, the kill switch and halts still apply |
| `RISK_MONITOR_FAILING` | The 15 s risk tick itself (kill-switch read included) failed 3 times in a row. Always blocks, flat or not |
| `LIVE_GUARD:CIRCUIT_BREAKER…` | LIVE mode only (permanently disabled, never seen on paper): `session_stats["consecutive_losses"]` (the current losing streak, reset by a winning close) reached the limit |

**Macro calendar expiry.** `macro_calendar_expiring end=YYYY-MM-DD` (ERROR, plus a
`macro_calendar_expiring` alert, once per session) means the FOMC/CPI/NFP blackout lists in
`app/orb_utilities.py` end within 60 days (`macro_calendar_coverage_end()`, the earliest
last-listed date of the three). Add the next year's dates from the official schedules;
`tests/test_macro_calendar_coverage.py` fails in CI over the same window.

If startup logs `halt_status_feed_unavailable`, the market-data feed refused the trading-status channel and halts are detected only from broker rejections.

---

## 5. DB Migration Failure (UNEXPECTED_SCHEMA)

**Symptoms:** `api` pod shows `Degraded` status. `api-setup-db` init container exited with code 1.

**Check the init container log:**

```bash
podman logs api-setup-db 2>&1 | tail -20
```

**Common output:**
```
UNEXPECTED_SCHEMA expected=0077_orb_liquidity_volume got=0076_orb_controls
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

The expected version in `setup_db.py` must match the head migration. After changing, rebuild and redeploy the paper image.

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

For the first paper mornings after the data pass, also work through
[paper-verification-checklist.md](paper-verification-checklist.md).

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
| `etf_floor_skipped sym=... reason=NO_DAILY_BARS` | Pre-market | ETF left out because daily bars could not be fetched |
| `daily_bars_sip_refused status=...` | Pre-market | Free SIP history refused; ATR/ADV come from IEX bars (understated volume) |
| `universe_trimmed_to_stream_cap kept=N dropped=[...]` | Pre-market | Universe cut to the 30-symbol stream limit (ETFs kept first) |
| `iex_volume_share_failed` | Pre-market | Liquidity cap falls back to raw IEX volume (much tighter sizing) |
| `or_baseline_fetched ... requests=N` | Pre-market | RVOL baselines loaded; a cold start needs about 16 requests |
| `alpaca_bars_rate_limited attempt=N` | Any | Alpaca returned 429 on bars; backing off (up to 5 times) |
| `candidates_not_streamed symbols=[...]` | 09:35 ET | Error: these candidates are not on the stream and cannot trigger |
| `candidate_filtered ... reason=NO_IEX_BASELINE` | 09:35 ET (debug) | No 14-session IEX baseline, so RVOL cannot be computed; symbol excluded |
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
| `order_submitted symbol=XYZ qty=N ... [oto]` | Entry window | OTO entry + stop leg sent to Alpaca |
| `oto_stop_leg_recorded symbol=XYZ stop=...` | Entry window | Broker stop leg ID recorded (no target — ADR-008) |
| `position_closed symbol=XYZ qty=N pnl=...` | Any | Trade completed; P&L recorded |
| `breakeven_trigger symbol=XYZ` | Monitoring | Only if `RULE_MANIFEST["breakeven_at_r"]` is set (off live): profit reached that R; moving stop to entry |
| `entry_window_closed` | close − 30 min (15:30 ET; earlier on early closes) | No new entries after this point |
| `entry_ttl_capped_at_cutoff symbol=XYZ ttl=600s capped=Ns` | Entry window | A resting entry's cancel was pulled in to fire by the entry cutoff |
| `macro_calendar_expiring end=...` | Session start | Macro blackout lists end within 60 days: update them |
| `eod_liquidation_start` | 15:45 ET | EOD exit phase begins |
| `eod_exit_submitted symbol=XYZ qty=N` | 15:45 ET | Market exit order sent |
| `orb_session_summary date=... entries_attempted=N` | Post-close | Session stats |
| `session_complete — sleeping Xs until next pre-market` | Post-close | Day complete; sleeping until next trading day |

---

## 9. Teardown and Redeploy

**Normal redeploy (data preserved)**: re-run the deploy with the target digests. It is idempotent and recreates only the pods that changed (`-e force_recreate=true` restarts all of them):

```bash
ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
  --vault-password-file ~/.altoguarda-vault-pass \
  -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
  -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest>
```

The DB volume (`altoguarda-paper-data`) is preserved. The next session on the restored DB will find the existing frozen session and use F9 restart path.

**Fresh database (nuclear option — loses all trading history):**

```bash
ansible-playbook -i ansible/inventory.ini ansible/down.yml
podman volume rm altoguarda-paper-data  # DESTROYS ALL TRADING DATA
ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
  --vault-password-file ~/.altoguarda-vault-pass \
  -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
  -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest>
```

Only do this if the DB is corrupted or you explicitly want a clean slate. All ORB sessions, positions, and P&L history is gone.

**To find the latest published paper image:**

```bash
gh api 'users/rrbanda/packages/container/alt-backend-paper/versions?per_page=1' --jq '.[0].name'
```

**To trigger a new paper image build from current main:**

```bash
date > .github/paper-release-request
git add .github/paper-release-request && git commit -m "ci: request paper release" && git push
# Wait ~10 minutes for paper-release-signer CI to complete, read the digest, then deploy it
ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
  --vault-password-file ~/.altoguarda-vault-pass \
  -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
  -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest>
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
