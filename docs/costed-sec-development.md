# SEC portfolio development, AR-001/004/006

The existing backtest API accepts a second SEC parameter digest. `EVENT_POLICY`
still selects the filing event study. `digest(app.research.sec_portfolio.POLICY)`
selects the chronological cash-account ledger. Both use the SEC strategy version.
Both remain research-only. ADR-0001/0002 and the frozen SEC historical reference
rules govern; `SEC_HOLDOUT_REVIEW_REQUIRED` protects the final evaluation.

1. Obtain an authorized membership manifest with `sourceRef` and dated `intervals`
   (`cik`, `symbol`, `knownAt`, `start`, `through`), including inactive issuers.
   Use a stable CIK/security crosswalk rather than projecting current tickers backward.
2. Assemble the costed `Bundle` (model in `app/research/sec_portfolio.py`) from
   original filed comparisons, per-security dated ATR warmup bars, exchange calendar
   and closes including shortened sessions, observed opens, historical regimes, sectors,
   and dated bid/ask/depth observations across the full holding interval. Record tape
   provenance and cost parameters. Daily closes alone cannot determine stop/fill order.
3. Content-address the operator export with the development-window boundaries:
   `python -m scripts.prepare_costed_portfolio --membership MEMBERS.json --tape TAPE.json
   --archive ARCHIVE --start YYYY-MM-DD --end YYYY-MM-DD`. Set `PEAD_RESEARCH_ARCHIVE`
   to the mounted archive and register the returned digest, policy digest, strategy
   version, `DEVELOPMENT` and distinct trial ID through `POST /strategies/{id}/backtests`.
4. Run the broker-free `python -m app.research.trial_worker`, poll the run and retrieve
   the research report. A completed small trial is still `INSUFFICIENT_DATA`.

The ledger uses settled cash, reservations across simultaneous candidates, sector and
heat caps, a bounded DAY limit, previous-close SMA-seeded Wilder ATR stop and session-20
exit. Entry uses a later quote and displayed size. The model cancels the remainder
of a partial entry, carries partial exits, and discounts execution prices by the
per-share slippage assumption. Exit proceeds become spendable the next session.
Incomplete exits invalidate the ledger. Synthetic ledger checks: a three-share
partial entry and gap exit lose $22.09 after costs; a session-20 exit gains $24.91.
These are arithmetic checks, not empirical strategy returns. The current estimator
does not qualify historical feed coverage, delisting outcomes, corporate actions or
the DEC-15 SPY total-return comparison. Those require independently reviewed inputs
and independent replay before any strategy promotion.
