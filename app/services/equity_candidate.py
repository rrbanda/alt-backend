"""AR-004: immutable candidate history. Reconstruction never grants risk-source authority."""

import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from app.brokers import alpaca_paper as paper
from app.research.alt_mom import ET, schedule
from app.research.decisions import digest

VERSION = "EXISTING_PAPER_RECONSTRUCTED_MINUTES_V1"


@dataclass(frozen=True)
class Release:
    candidate: str
    private_path: Path
    independent_review: str
    not_before: datetime
    expires: datetime


# Privileged deployment configuration: pin independently reviewed evidence, never an API input.
RELEASES: dict[tuple[str, str, str], Release] = {}


def active_reference(scope, desk, native, now):
    r = RELEASES.get((scope, desk, native))
    if r and r.independent_review and r.not_before <= now < r.expires:
        return r.candidate
    return None


def private_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_size > 64 * 1024 * 1024:
            raise ValueError("PRIVATE_EQUITY_ARTIFACT_REQUIRED")
        raw = f.read(64 * 1024 * 1024 + 1)
    return json.loads(raw), sha256(raw).hexdigest()


def build(bundle, evidence_sha, scope, desk, postings=None):
    """Replay exact fills and price marks. Date-only cash records produce bounds.

    A supplemental independently evidenced *effective* timestamp may resolve a posting.
    Generating a point series still does not certify funding, inventory, or price provenance.
    """
    from app.services.momentum_risk import FLOW, flows_and_inventory, position_marks
    from scripts.existing_equity_review import reconstruct

    rows = bundle["activities"]
    by_id = {r["id"]: r for r in rows}
    if len(by_id) != len(rows):
        raise ValueError("DUPLICATE_ACTIVITY")
    flows, ledger, cash = flows_and_inventory(rows)
    obs = bundle["brokerSample"]
    if (
        obs["native"] != bundle["sourceAccount"]
        or obs["account"]["id"] != obs["native"]
        or Decimal(obs["account"]["cash"]) != cash
    ):
        raise ValueError("CANDIDATE_ACCOUNT_MISMATCH")
    sample = obs | {k: paper.stamp(obs[k]) for k in ("start", "end")}
    position_marks(sample, ledger, {}, sample["end"])
    postings = postings or {}
    if not set(postings) <= by_id.keys():
        raise ValueError("POSTING_NOT_IN_LEDGER")
    for key, record in postings.items():
        r = by_id[key]
        if (
            r["activity_type"] == "FILL"
            or not record["sourceRef"]
            or paper.stamp(record["effectiveAt"]).astimezone(ET).date().isoformat() != r["date"]
        ):
            raise ValueError("EFFECTIVE_POSTING_REVIEW_REQUIRED")
    marks = {}
    for i, page in enumerate(bundle["bars"]):
        if bool(page.get("next_page_token")) != (i < len(bundle["bars"]) - 1):
            raise ValueError("INCOMPLETE_MARK_PAGINATION")
        for symbol, bars in page["bars"].items():
            for b in bars:
                key = (symbol, int(paper.stamp(b["t"]).timestamp()))
                val = Decimal(str(b["c"]))
                if key in marks or not val.is_finite() or val <= 0:
                    raise ValueError("INVALID_MINUTE_MARK")
                marks[key] = val
    history = bundle["history"]
    created = paper.stamp(obs["account"]["created_at"])
    days = [
        d
        for d, c in sorted(
            schedule(created.astimezone(ET).date(), sample["end"].astimezone(ET).date()).items()
        )
        if created < c <= sample["end"]
    ]
    if not days or len(days) != len(history):
        raise ValueError("CANDIDATE_SESSION_GAP")
    calendar = schedule(days[0], days[-1])
    unresolved = [r for r in rows if r["id"] not in postings]
    days_out = []
    problems = set()
    for day, h in zip(days, history, strict=True):
        page = h["page"]
        op = datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET)
        stamps = list(range(int(op.timestamp()), int(calendar[day].timestamp()) + 1, 60))
        if (
            h["account"] != obs["native"]
            or stamps != page["minutes"]
            or paper.stamp(page["start"]) != op
            or paper.stamp(page["end"]) != calendar[day]
        ):
            raise ValueError("CANDIDATE_MINUTE_GAP")
        bounds = []
        residuals = []
        minute_flows = [{} for _ in stamps]
        from bisect import bisect_left

        for row in rows:
            if row["activity_type"] in FLOW and row["date"] == str(day):
                timing = postings.get(row["id"])
                if not timing:
                    problems.add("EXTERNAL_FLOW_TIMING_UNVERIFIED")
                    continue
                idx = bisect_left(stamps, paper.stamp(timing["effectiveAt"]).timestamp())
                if idx == len(stamps):
                    problems.add("EXTERNAL_FLOW_OUTSIDE_SESSION_REVIEW_REQUIRED")
                    continue
                bucket = minute_flows[idx]
                kind = row["activity_type"]
                bucket[kind] = str(Decimal(bucket.get(kind, "0")) + Decimal(row["net_amount"]))
        for ts, original in zip(stamps, page["equity"], strict=True):
            t = datetime.fromtimestamp(ts, UTC)
            point = reconstruct(t, unresolved, marks)["equityBounds"]
            if point is None:
                problems.add("MISSING_HISTORICAL_MARK")
                bounds.append(None)
                residuals.append(None)
                continue
            known = sum(
                (
                    Decimal(by_id[key]["net_amount"])
                    for key, r in postings.items()
                    if paper.stamp(r["effectiveAt"]) <= t
                ),
                Decimal(0),
            )
            lo, hi = (v + known for v in point)
            if lo != hi:
                problems.add("POSTING_TIME_UNRESOLVED")
            bounds.append([str(lo), str(hi)])
            v = Decimal(original)
            residuals.append(str(v - min(max(v, lo), hi)))
        days_out.append(
            dict(
                day=str(day),
                originalDigest=digest(page),
                bounds=bounds,
                residuals=residuals,
                flows=minute_flows,
            )
        )
    if bundle["corporateActions"].get("next_page_token"):
        problems.add("INCOMPLETE_CORPORATE_ACTIONS")
    # Original dates and quantities are independently compared again when risk is captured.
    return dict(
        version=VERSION,
        scope=scope,
        desk=desk,
        native=obs["native"],
        sourceSha256=evidence_sha,
        effectivePostingEvidence=postings,
        activities={k: digest(r) for k, r in by_id.items()},
        externalFlowUsd=str(sum(flows.values())),
        cutoff=sample["end"].isoformat(),
        days=days_out,
        blockers=sorted(problems),
        status="CANDIDATE_ONLY",
    )


def reviewed_pages(scope, desk, native, now, pages, rows):
    """Overlay only the explicitly released prefix; never edit original DB pages."""
    r = RELEASES.get((scope, desk, native))
    if not r:
        return pages, None
    ref = active_reference(scope, desk, native, now)
    if not ref:
        raise ValueError("EQUITY_CERTIFICATION_EXPIRED")
    candidate, _ = private_json(r.private_path)
    if (
        digest(candidate) != ref
        or candidate["version"] != VERSION
        or candidate["blockers"]
        or (candidate["scope"], candidate["desk"], candidate["native"]) != (scope, desk, native)
        or not candidate["days"]
        or len(candidate["days"]) > len(pages)
    ):
        raise ValueError("EQUITY_CERTIFICATION_MISMATCH")
    cutoff = paper.stamp(candidate["cutoff"])
    current = {x["id"]: digest(x) for x in rows}
    known = candidate["activities"]
    if any(current.get(k) != v for k, v in known.items()):
        raise ValueError("CERTIFIED_ACTIVITY_CHANGED")
    for x in rows:
        if x["id"] not in known:
            if (
                paper.stamp(x["transaction_time"]) <= cutoff
                if x["activity_type"] == "FILL"
                else x["date"] <= cutoff.astimezone(ET).date().isoformat()
            ):
                raise ValueError("LATE_ACTIVITY_REQUIRES_REVIEW")
    result = list(pages)
    for i, day in enumerate(candidate["days"]):
        d, page = pages[i]
        if (
            d != day["day"]
            or digest(page) != day["originalDigest"]
            or len(day["bounds"]) != len(page["minutes"])
            or any(not b or b[0] != b[1] for b in day["bounds"])
        ):
            raise ValueError("CERTIFIED_HISTORY_CHANGED")
        result[i] = (d, page | dict(equity=[b[0] for b in day["bounds"]], flows=day["flows"]))
    return result, ref
