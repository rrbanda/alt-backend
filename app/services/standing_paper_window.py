"""AR-002/004: entry-window predicate for the proposed seven-day Paper profile.

No activation, broker transport or authority to manage outstanding positions.
Only a verified, stored owner grant may supply the grant-side inputs.
"""

from datetime import datetime, timedelta


def entry_blockers(
    *,
    mode: str,
    endpoint: str,
    bound_account: str,
    observed_account: str,
    issued: datetime,
    expires: datetime | None,
    now: datetime,
    grant_epoch: int,
    current_epoch: int | None,
    revoked: bool,
    incident_clear: bool,
    until_disabled: bool = False,
    dated: bool = False,
    signed_pilot: bool = False,
    trading_approved: bool = True,
) -> tuple[str, ...]:
    if any(
        t.tzinfo is None or t.utcoffset() is None
        for t in (issued, now, *((expires,) if expires is not None else ()))
    ):
        return ("INVALID_CLOCK",)
    reasons = []
    if mode != "PAPER" or endpoint.rstrip("/") != "https://paper-api.alpaca.markets":
        reasons.append("PAPER_ONLY")
    if not bound_account or observed_account != bound_account:
        reasons.append("ACCOUNT_MISMATCH")
    if (
        (expires is None) != until_disabled
        or expires is not None
        and not dated
        and expires.timestamp() - issued.timestamp() != timedelta(days=7).total_seconds()
    ):
        reasons.append("INVALID_TERM")
    if now < issued or expires is not None and now >= expires:
        reasons.append("OUTSIDE_GRANT_WINDOW")
    if (
        type(current_epoch) is not int
        or type(grant_epoch) is not int
        or current_epoch != grant_epoch
        or grant_epoch < 0
        or (not signed_pilot and grant_epoch != 0)
    ):
        reasons.append("EMERGENCY_GENERATION_INVALID")
    if revoked is not False or incident_clear is not True:
        reasons.append("DISABLED_OR_INCIDENT_UNRESOLVED")
    if not trading_approved:
        reasons.append("GRANT_NOT_APPROVED_BY_CONFIG")
    return tuple(reasons)
