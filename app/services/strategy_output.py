"""AR-001: read-only strategy result projection shared by backend and HTTP consumers."""

from fastapi import HTTPException


async def page(db, *, account_id, mode, version, batch, cursor, attempt=None, active=True):
    failed = attempt is not None and attempt.scan_id is None
    if batch and (batch.result["strategyVersion"] != version or batch.mode != mode):
        raise HTTPException(409, {"error": "STRATEGY_RESULT_BINDING_MISMATCH"})
    rows = batch.selections if batch else []
    result = batch.result if batch else {}
    reasons = attempt.result.get("reasons", []) if failed else result.get("reasonCodes", [])
    outcome = (
        "PAUSED" if not active else "UNAVAILABLE" if failed else "MATCHES" if rows else "NO_MATCHES"
    )
    message = {
        "PAUSED": "Strategy paused. These are past observations.",
        "UNAVAILABLE": "The latest scan failed. Any displayed stocks are from an earlier scan.",
        "MATCHES": f"{len(rows)} stock(s) matched within the scanned universe.",
        "NO_MATCHES": "No stocks matched within the scanned data.",
    }[outcome]
    coverage = (attempt.result if failed else result).get("issuerCoverage")
    if cursor is not None:
        ids = [s["signalId"] for s in rows]
        if cursor not in ids:
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        rows = rows[ids.index(cursor) + 1 :]
    return dict(
        accountId=account_id,
        mode=mode,
        strategyVersion=version,
        scanStatus="FAILED" if failed else result["coverage"],
        observedAt=attempt.observed if attempt else batch.created,
        lastSuccessfulScanAt=batch.created if batch else None,
        strategyResult=dict(
            issuerCoverage=coverage,
            source="SCHEDULED" if attempt else "AD_HOC",
            outcome=outcome,
            message=message,
            session=attempt.session if attempt else batch.session,
            reasonCodes=reasons,
            itemsScanId=batch.id if batch else None,
            itemsSession=batch.session if batch else None,
            evaluated=None if failed else result.get("evaluated"),
            matched=None if failed else result.get("matched"),
        ),
        nextCursor=rows[99]["signalId"] if len(rows) > 100 else None,
        items=[dict(row, evidence=batch.evidence.get(row["signalId"])) for row in rows[:100]],
    )
