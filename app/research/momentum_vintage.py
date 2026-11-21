"""AR-001/006: offline development-sample evidence contract; no order transport."""

from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, Field

from app.research.alt_mom import ET, Batch, scan
from app.research.decisions import Frozen

Kind = Literal[
    "listings",
    "delistings",
    "daily",
    "actions",
    "earnings",
    "quotes",
    "trades",
    "halts",
    "portfolio",
    "costs",
]
DAILY = {"listings", "delistings", "daily", "actions", "earnings"}
EXECUTION = {"quotes", "trades", "halts", "portfolio", "costs"}
SAMPLE = {
    date(2016, 1, 4): "warmup boundary",
    date(2020, 3, 16): "blocked regime",
    date(2021, 7, 22): "earnings window: AAPL",
    date(2022, 1, 7): "archived directories, permitted regime",
    date(2022, 6, 8): "FB to META transition",
    date(2022, 9, 29): "CTXS delisting transition",
    date(2023, 6, 30): "permitted regime",
}


class Vintage(Frozen):
    kind: Kind
    provider: str = Field(min_length=1)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    publicationProof: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    effectiveFrom: date
    effectiveThrough: date
    publishedAt: AwareDatetime | None
    retrievedAt: AwareDatetime
    method: Literal["ARCHIVED_PUBLICATION", "DATED_REFERENCE", "RETROSPECTIVE"]


class Packet(Frozen):
    version: Literal["ALT_MOM_HISTORICAL_INPUT_V1"]
    session: date
    decisionAt: AwareDatetime
    sources: tuple[Vintage, ...]


def development(day):
    if not date(2016, 1, 1) <= day < date(2024, 1, 1):
        raise ValueError("OUTSIDE_DEVELOPMENT")


def inspect(packet, root, *, at, required):
    """Verify byte integrity, coverage date and availability independently.
    This is evidence intake, not certification of universe/market-feed completeness.
    """
    development(packet.session)
    if packet.decisionAt.astimezone(ET).date() != packet.session or at < packet.decisionAt:
        raise ValueError("DECISION_CLOCK_INVALID")
    valid = set()
    rejected = []
    for s in packet.sources:
        if s.kind not in required:
            continue
        checks = [s.sha256] + ([s.publicationProof] if s.publicationProof else [])
        if any(
            not (Path(root) / h).is_file() or sha256((Path(root) / h).read_bytes()).hexdigest() != h
            for h in checks
        ):
            reason = "SOURCE_BYTES_MISSING_OR_CHANGED"
        elif not s.effectiveFrom <= at.astimezone(ET).date() <= s.effectiveThrough:
            reason = "EFFECTIVE_COVERAGE_MISSING"
        elif (
            s.method != "ARCHIVED_PUBLICATION"
            or not s.publicationProof
            or not s.publishedAt
            or s.publishedAt > min(s.retrievedAt, at)
        ):
            reason = "PUBLICATION_VINTAGE_UNPROVEN"
        else:
            valid.add(s.kind)
            continue
        rejected.append((s.kind, reason))
    return dict(missing=sorted(required - valid), rejected=rejected)


def daily_screen(packet, root, batch: Batch, *, reviewed_manifest):
    """A reviewed manifest binds normalized batch bytes to all raw source refs.
    Never infer an approved mapping from a source name or an effective date."""
    from app.research.decisions import digest

    if packet.session != batch.session or packet.decisionAt != batch.decisionAt:
        raise ValueError("BATCH_BINDING_MISMATCH")
    check = inspect(packet, root, at=packet.decisionAt, required=DAILY)
    binding = digest([packet.model_dump(mode="json"), batch.model_dump(mode="json")])
    if check["missing"] or check["rejected"] or binding not in reviewed_manifest:
        return dict(status="DATA_UNAVAILABLE", audit=check, signals=None, quoteRequests=[])
    result = scan(batch)
    if any(
        any(
            k in {"MEMBERSHIP_UNKNOWN", "EARNINGS_UNKNOWN", "BAR_COVERAGE_OR_VINTAGE_INVALID"}
            for k in r["reasons"]
        )
        for r in result["evaluated"]
    ):
        return dict(status="DATA_UNAVAILABLE", signals=None, quoteRequests=[])
    return dict(
        status="SCREENED",
        signals=result["ranked"],
        source=result["sourceDigest"],
        quoteRequests=[r["assetId"] for r in result["ranked"]],
    )
