"""AR-001: publish ALT-MOM-01 daily rankings through the existing PostgreSQL desk scan."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal

from fastapi import HTTPException

from app.config import settings
from app.research.alt_mom import Batch, scan
from app.research.decisions import Frozen


class Archive(Frozen):
    evidenceClass: Literal["TEST_FIXTURE", "PROVIDER_ARCHIVE"]
    universeComplete: bool
    batch: Batch


def selections_for(day):
    if not settings.ALT_MOM_SCAN_ARCHIVE:
        raise HTTPException(503, {"error": "MOMENTUM_ARCHIVE_NOT_CONFIGURED"})
    try:
        with (Path(settings.ALT_MOM_SCAN_ARCHIVE) / (day.isoformat() + ".json")).open(
            "rb"
        ) as stream:
            data = stream.read(128 * 1024 * 1024 + 1)
        if len(data) > 128 * 1024 * 1024:
            raise ValueError()
        a = Archive.model_validate_json(data)
        b = a.batch
        if (
            b.session != day
            or b.decisionAt > datetime.now(UTC)
            or a.evidenceClass == "TEST_FIXTURE"
            and settings.ENVIRONMENT != "test"
        ):
            raise ValueError()
        result = scan(b)
    except FileNotFoundError:
        raise HTTPException(503, {"error": "MOMENTUM_SESSION_EXPORT_MISSING"}) from None
    except (OSError, ValueError, ArithmeticError):
        raise HTTPException(422, {"error": "INVALID_MOMENTUM_SESSION_EXPORT"}) from None
    unknown = sum(
        any(
            r in {"BAR_COVERAGE_OR_VINTAGE_INVALID", "MEMBERSHIP_UNKNOWN", "EARNINGS_UNKNOWN"}
            for r in i["reasons"]
        )
        for i in result["evaluated"]
    )
    incomplete = bool(unknown or not a.universeComplete)
    rows = []
    evidence = {}
    for i in result["ranked"]:
        sid = i["signalId"]
        rows.append(
            dict(
                signalId=sid,
                instrumentId=i["assetId"],
                symbol=i["ticker"],
                previousStage=None,
                stage="MATCHED",
                eligibility="RESEARCH_ONLY",
                reasonCodes=["MOMENTUM_BREAKOUT", "STRATEGY_NOT_QUALIFIED"],
                ticketId=None,
                orderId=None,
                positionId=None,
                orderStatus="NO_ORDER",
            )
        )
        refs = [b.universeRef, b.barsRef, b.earningsRef, result["sourceDigest"]]
        evidence[sid] = dict(
            signalId=sid,
            snapshotId=result["sourceDigest"],
            strategyVersion="ALT-MOM-01.1.0.0",
            observedAt=b.decisionAt.isoformat(),
            conditions=[
                dict(
                    name="excess_return_126",
                    measuredValue=format(round(Decimal(i["measurements"]["rs126"]), 18), "f"),
                    unit="fraction",
                    comparator="GTE",
                    threshold="0.05",
                    result="PASS",
                    evidenceRefs=refs,
                )
            ],
            vetoes=["RESEARCH_ONLY"],
            citations=refs,
            commentary="Entry minute determined by standing timing policy on "
            + result["entrySession"],
        )
    return (
        rows,
        evidence,
        len(result["evaluated"]) - unknown,
        ["RESEARCH_ONLY"] + (["INCOMPLETE_INPUT_COVERAGE"] if incomplete else []),
        incomplete,
    )
