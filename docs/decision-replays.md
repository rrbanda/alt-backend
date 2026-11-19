# Two reproducible decisions (D03/D06–08/D12–14/D18 initial slice)

AR-001/004/005/006; ADR-0001/0002. Evaluation is read-only with respect to the investment
book. Authenticated owner requests persist an immutable research artifact in PostgreSQL
(migration `0006`): supplied observations, evaluation time, frozen reference policy,
version and digests, measurements, reasons and outcome. These are additive research
operations in the canonical V1 contract since release `0.2.0`.

With `DESK_TOKEN` from the normal desk assertion flow and a migrated running backend:

```sh
api=http://localhost:8000/api/v1/research/decision-replays
python examples/decision_packets.py t2 > decision-input.json
curl -fsS -H "Authorization: Bearer $DESK_TOKEN" -H 'Idempotency-Key: replay-t2-1' \
  --json @decision-input.json "$api" > decision-result.json
id=$(jq -er .decisionId decision-result.json)
curl -fsS -H "Authorization: Bearer $DESK_TOKEN" "$api/$id/verification"
```

`h1`, `t1`, `t2` and `p1` generate editable synthetic packets. Repeat with different
packet/key pairs. An unchanged key/packet returns the same ID. GET by ID returns the
original facts (private); verification reruns the evaluator and compares the stored
verdict. Input account labels refer only to simulated accounts. A new packet cannot
reserve cash, mint a ticket or alter an existing decision.

For agent commentary, use `GET /research/decision-replays/{id}/explanation` through an
authorized server-side tool. That projection returns only evidence class, reference
policy, qualitative outcome/reasons, binding constraints and pass/fail conditions.
The private full decision is for the authenticated desk, not the model.

### Ask about a decision (AR-007)

Apply migration `0007`. With the variables and returned decision ID above, this is the
same conversation sequence used by Trading → Activity → Explain decision:

```sh
desk="${api%/research/decision-replays}"
auth="Authorization: Bearer $DESK_TOKEN"
thread=$(curl -fsS -H "$auth" -H "Idempotency-Key: explain-$id" \
  --json "$(jq -nc --arg id "$id" '{title:"Decision explanation",decisionId:$id}')" "$desk/threads")
thread_id=$(jq -er '.threadId' <<<"$thread")
revision=$(jq -er '.revision' <<<"$thread")
curl -fsS -H "$auth" -H "Idempotency-Key: why-$thread_id" \
  --json "$(jq -nc --argjson rev "$revision" '{expectedRevision:$rev,text:"Explain this decision"}')" \
  "$desk/threads/$thread_id/messages"
```

The stored-record responder supports questions about the replay outcome. It cites the
immutable decision and returns `decisionRevision` with the answer. Unsupported questions
return `503`; no external inference is configured for this path. Threads created before
`0007` lack owner/mode bindings; they are preserved in storage but not exposed by this API.

**P1/P2 event simulation:** in a separate offline Python 3.12 research environment
without broker credentials:

```sh
pip install -e '.[research]'
python examples/decision_packets.py p1 > decision-input.json
python -m app.research.nautilus_replay decision-input.json examples/replay-quotes.json
```

NautilusTrader 1.231.0 advances the clock. The first quote evaluates the observed book;
the next quote submits a simulated limit buy. A simulated stop covers each entry fill.
The supplied round-trip fee reserve is split equally per entry/exit order. This tape's
independent ledger is 41 × (97.50 − 104.00) − 2.00 = **−268.50 USD**. An open or
unfilled position has no closed-trade net result. These are simulator mechanics, not
Alpaca stop or fill qualification.

Scope: supplied comparable EPS, source timestamps, regular-session tape, instrument
classification and available IRA menu are research inputs, not verified entitlements.
The household reference objective is an exact target with cent-denominated exchanges,
zero fees, and no sales; failure means this route cannot be shown feasible, not that
every alternative is impossible. Trading uses frozen reference thresholds, an explicitly
supplied risk budget fraction, net settled cash, household sector capacity and a fee
reserve. Exchange-calendar verification, halts, other portfolio caps, concurrent
reservations, vendor vintage verification, walk-forward/holdout and strategy promotion
remain separate gates (Q2/Q3/Q5, E02/E03). Private records are for server-side display;
do not forward raw balances or holdings to an LLM.
