---
name: Bug report
about: A defect in trading logic, API behaviour, or infrastructure
labels: bug
assignees: ''
---

## Description

**What happened:**

**What was expected:**

---

## Reproduction steps

1. 
2. 
3. 

---

## orb-worker log snippet

Paste the key log lines around the issue. Use this grep to extract relevant lines:

```bash
podman logs orb-worker-orb-worker 2>&1 \
  | grep -v "HTTP Request\|For more information" \
  | grep -E "symbol=TICKER|ERROR|FAILED|reconcile|position_closed|emergency" \
  | head -40
```

```
# paste log lines here
```

---

## DB state query

Run the relevant query against the live DB and paste output:

```bash
# Today's session and positions:
podman run --rm --network altoguarda-paper \
  -e PGPASSWORD="<db_admin_password>" \
  postgres:16-alpine \
  psql -h db -U postgres -d observer -c \
  "SELECT p.symbol, p.state, p.actual_quantity, p.actual_avg_entry,
          p.actual_stop_price, p.realized_pnl_usd, p.broker_order_id
   FROM orb_positions p
   JOIN orb_sessions s ON s.id = p.session_id
   WHERE s.session = CURRENT_DATE
   ORDER BY p.submitted_at DESC"
```

```
# paste output here
```

---

## Environment

- **Paper image digest:** `ghcr.io/rrbanda/alt-backend-paper@sha256:` (from `podman inspect orb-worker-orb-worker --format "{{.Image}}"`)
- **Session date:** YYYY-MM-DD
- **Account ID (last 4 chars):** e.g., `NLCU`
- **Schema version:** (from `SELECT version_num FROM alembic_version`)

---

## Impact

- [ ] Affected a live paper trade (position opened or closed incorrectly)
- [ ] Caused incorrect P&L recording
- [ ] Triggered daily loss limit prematurely
- [ ] API or dashboard returned wrong data
- [ ] CI failure (not a trading impact)
- [ ] Other: ___
