# AR-002/003: first Alpaca Paper order feasibility record

**Verdict (2026-11-19): UNSUPPORTED through the documented US equities Trading API
and pinned alpaca-py 0.45.0 for this exact order profile.** This is an API/SDK review
by the backend implementation session, not an independent risk sign-off or an
observation of broker fills. E04 account conformance remains open.

The signed profile requires a bounded limit buy, native DAY expiry, a stop-only
GTC exit and known coverage for filled units after a partial entry. The [Alpaca
order guide](https://docs.alpaca.markets/us/docs/orders-at-alpaca#oto-orders)
describes OTO with one `time_in_force`. In the [SDK request
reference](https://alpaca.markets/sdks/python/api_reference/trading/requests.html),
the parent has a TIF; `StopLossRequest` has `stop_price` and optional `limit_price`.
The regression test passes `gtc` to the child and examines the actual serialization:
the wire object contains only `stop_price`. There is no independently encoded
child lifetime. No assumption about an undocumented provider default qualifies it.

The bracket form requires both a stop and a take-profit; its documentation
describes activating exits after the entry is completely filled. Neither a
bracket, a GTC parent cancelled by a local scheduler, nor a second independent
order sent after a fill preserves the current contract across disconnection.
`GET /api/v1/capabilities?provider=ALPACA&task=paper_execution` reports the verdict;
the dispatcher remains restricted independently.

To reopen: obtain a dated provider specification or written confirmation for the
exact account/order form and repeat serialization review. If representable,
separately authorize controlled paper probes. Capture native parent/child IDs,
accepted lifetimes, partial fill and protected units, close-of-session expiry,
next-session stop observation, and lost-ACK/restart reconciliation. A response to
order submission alone closes none of those cases. Any intentionally different
terms require explicit policy revision and fresh strategy validation first.
