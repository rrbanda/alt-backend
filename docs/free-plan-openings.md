# STRAT-002 free-plan opening replay (AR-001/006)

From `alt-backend`, run `python -m scripts.free_plan_openings REVIEW --all-reviewed --output DIRECTORY`.
`REVIEW` is the content-addressed `original-review-….json` beside the pinned Q3
2022 filing queue. `--filed YYYY-MM-DD` selects one cohort. The command evaluates
only dates in this development population; it does not inspect held-out data.

The default reader requests historical bars, trades and quotes with explicit
`feed=sip` and dated symbol mapping using the market-data credentials. Queries
are paced and must end at least 15 minutes in the past. Allow 17 minutes and
11 seconds after the regular open for the entire lookup interval. The *modeled*
quote must still be within the original opening decision window. A late or
missing observation cannot pass. Each cohort receipt retains unresolved
securities, uses `executionAuthority: NONE`, and records no fills.

For offline reproduction, add `--from-cache PATH_TO_OPENING_RECEIPT`. Keep
its hashed response pages alongside the receipt. The reader verifies the
receipt, response hashes, symbols, dates and page chains before recomputing
the decision. A cohort with missing pages is reported unverified. Receipts
are saved by content hash, so the same evidence produces the same result.
