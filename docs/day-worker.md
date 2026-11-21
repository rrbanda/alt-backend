# AR-002/003: same-session paper exit worker

The worker consumes a managed entry's frozen `dayCandidate`. No public route
accepts candidate terms. The current issuer still refuses DAY tickets; no DAY
study or gateway release is enrolled. OpenAPI 0.21.0 is unchanged.

At entry expiry the worker cancels only the observed parent, including a
working zero-fill buy. Late confirmed buy fills still get their own protective
stop. At the exit target it reconciles the terminal parent, independently
observed executions, all stop orders, positions and open orders. It cancels one
owned working stop at a time. Only a verified positive remainder permits a
regular-hours simple **market sell, DAY TIF**, with a stable client order ID.
This form has price risk and does not guarantee a fill before close.

Each action has an append-only, unique PostgreSQL claim committed before HTTP.
A crash before sending and a lost acknowledgment are both ambiguous: subsequent
cycles look up the claimed order and reconcile. They never rearm it.
Once protection is canceled, an uncertain or unauthorized sell can leave a
residual unprotected. Freeze, alert and require review; no replacement or
next-day liquidation. A fresh, corroborated closing fill is reported as `DAY_15M`.

Dispatch requires the original current signed grant, frozen accepted handoff,
unrevoked entry release, exact issuer manifest and a time-limited per-leg
endorsement of the procedure by both owner and independent gateway reviewer.
Native identity and fresh regular-session clock must agree with the frozen
session close. The endorsement is rechecked immediately before each write.
The issuer requires strategy qualification. Paper position weights are observational.
A research handoff, gate flag or session-20 signature cannot
enable DAY execution.

Worker tests use disposable PostgreSQL, isolated signing material and simulated
Alpaca HTTP. They do not certify Alpaca acceptance, trading performance or
economic qualification.
