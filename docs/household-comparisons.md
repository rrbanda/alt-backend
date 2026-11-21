# Statement-based IRA comparison and Hermes integration (AR-005/007)

Apply migration 0012. All calls require an owner assertion. Commands also require
`Idempotency-Key`. No agent runtime is installed in the API.

1. Use the existing account enrollment and evidence upload operations. For a manual
   IRA or taxable full JSON statement, `POST /accounts/{id}/imports` previews its rows.
   Confirm its `importId` using `POST /plan-imports/{importId}/confirm`.
2. On the IRA statement only, include the optional source object `iraPlanning`, e.g.
   `{"availableCashUsd":"95000","centDenominatedNoFeeFunds":{"EQUITY":"E","BOND":"B"}}`.
   These are explicit participant-provided scenario assumptions. They are not
   a verified trading permission or evidence that cash has settled at a broker.
3. Confirm the household mandate. Get `/household` and `/household/mandate`. Pass the
   returned `snapshotId`, `mandateId` and `mandateRevision` to `POST /household/plans`.
   Only the accounts named by that mandate participate in the arithmetic. This
   implementation requires one funding IRA, confirmed full statements, equity/bond/cash
   targets, eligible cent-denominated no-fee exchanges, and sufficient available
   IRA cash after the reserve and known commitments. No taxable sales or transfers.
   An infeasible route has reasons, no legs and null residual. Wrong snapshot or
   mandate revision is a conflict. A plan document is a nonbinding comparison.
4. Read the saved plan or `/decision-contexts/WEALTH_PLAN/{planId}?revision=1`.
   `POST /decision-contexts/commentary` accepts `{"context":{"kind":"WEALTH_PLAN",
   "resourceId":"…","revision":1},"task":"COMPARE_WITH_KEEP"}`. Other supported tasks:
   `EXPLAIN_OUTCOME`, `EXPLAIN_EVIDENCE_GAPS`. For a signal include `accountId`.
   `HERMES_API_URL`, `HERMES_MODEL`, `HERMES_API_KEY` configure the existing harness.
   The API sends qualitative facts and the requested task; the harness owns inference,
   tools and skills. Citations and all numeric terms come from FastAPI. Treat returned
   commentary as untrusted display text, never as a command. Use a read-only Hermes
   deployment profile with no transaction grants.
5. On timeout, unsupported response or missing configuration, `HERMES_UNAVAILABLE`
   includes the same decision facts. If the mandate, statement or commitments have
   changed during the call, the historical plan remains readable and commentary is
   discarded. Repeat a command key to retrieve its original response; read the
   context again for its current status.

The local proof is `tests/surface/test_curl_desk.py` (real FastAPI/DB/curl) and
`tests/surface/test_hermes_boundary.py` (outbound harness protocol, simulated responses).
