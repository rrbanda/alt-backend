"""AR-001/006. Research-only delayed opening decisions on the free historical SIP feed."""

import argparse
import json
import os
import re
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pandas as pd

from app.services.sec_sessions import entry_window
from scripts.sec_free_coverage import read_pages
from scripts.sec_review_openings import inspect

DELAY = timedelta(minutes=15)
# inspect requests up to 2 minutes of opening trades, then up to 10s of quotes.
LOOKUP_SPAN = timedelta(minutes=2, seconds=10)


def verified_file(path, expected):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected:
        raise ValueError("EVIDENCE_DIGEST_MISMATCH")
    return json.loads(raw)


def review_items(path):
    m = re.fullmatch(r"original-review-([0-9a-f]{64})\.json", path.name)
    if not m:
        raise ValueError("EXPECTED_CONTENT_ADDRESSED_REVIEW")
    review = verified_file(path, m[1])
    # These inputs belong to the already inspected development population.
    if review["sourceQueue"] != "2d17c9849a546e676c62aea01d40b090cf154761c8c90f801b3c1b717f973f8a":
        raise ValueError("UNREGISTERED_DEVELOPMENT_QUEUE")
    qid = review["sourceQueue"]
    queue = verified_file(path.parent / f"filing-review-{qid}.json", qid)

    def identity(r):
        return tuple(
            r[k] for k in ("accession", "issuerCik", "filed", "sessionOpen", "sessionClose")
        )

    if Counter(map(identity, review["items"])) != Counter(map(identity, queue)):
        raise ValueError("REVIEW_POPULATION_CHANGED")
    return m[1], review["items"]


def archived_reader(source, hashes):
    """Consume the pinned response pages in their original query order."""
    pages = iter(hashes)

    def read(_client, kind, symbol, params, _dest):
        out = []
        used = []
        tokens = set()
        for h in pages:
            if not re.fullmatch("[0-9a-f]{64}", h):
                raise ValueError("INVALID_PAGE_HASH")
            b = verified_file(source / (h + ".json"), h)
            d = b.get(kind)
            if not isinstance(d, dict) or set(d) != {symbol}:
                raise ValueError("CACHED_QUERY_MISMATCH")
            for row in d[symbol]:
                if (
                    not pd.Timestamp(params["start"])
                    <= pd.Timestamp(row["t"])
                    <= pd.Timestamp(params["end"])
                ):
                    raise ValueError("CACHED_WINDOW_MISMATCH")
                out.append(row)
            used.append(h)
            token = b["next_page_token"]
            if token is None:
                return out, used
            if not isinstance(token, str) or not token or token in tokens:
                raise ValueError("BAD_PAGE_CHAIN")
            tokens.add(token)
        raise ValueError("INCOMPLETE_PAGE_CHAIN")

    return read


def old_enough(opened, now):
    if opened.utcoffset() is None or now.utcoffset() is None:
        raise ValueError("TIMEZONE_REQUIRED")
    return now >= opened + LOOKUP_SPAN + DELAY + timedelta(seconds=1)


def sandbox_check(client, item, directory, reader, now):
    op, cl = entry_window(date.fromisoformat(item["filed"]))
    if pd.Timestamp(item["sessionOpen"]) != op or pd.Timestamp(item["sessionClose"]) != cl:
        raise ValueError("FILING_SESSION_MISMATCH")
    if not old_enough(op, now):
        return dict(state="WAITING_FOR_FREE_DATA")
    if item["status"] != "EPS_AND_COVER_MATCH":
        return dict(state=item["status"])
    if len(item["originalReview"]["classes"]) != 1:
        raise ValueError("SECURITY_CLASS_AMBIGUOUS")

    def guarded(c, kind, sym, params, d):
        if pd.Timestamp(params["end"]) > now - DELAY:
            raise ValueError("RECENT_DATA_REQUEST_BLOCKED")
        return reader(c, kind, sym, params, d)

    result = inspect(client, item, directory, page_reader=guarded)
    if pd.Timestamp(result["firstQuote"]["t"]) >= op + timedelta(minutes=1):
        result["state"] = "OPENING_WINDOW_MISSED"
    return result


def run(review_path, filed, directory, cache=None):
    digest, items = review_items(review_path)
    cohort = [r for r in items if r["filed"] == filed]
    if not cohort:
        raise ValueError("NO_REVIEW_FOR_FILING_DATE")
    directory.mkdir(mode=0o700, exist_ok=True, parents=True)
    by_accession = {}
    if cache:
        h = cache.stem
        if not re.fullmatch("[0-9a-f]{64}", h):
            raise ValueError("INVALID_CACHE_RECEIPT")
        source = verified_file(cache, h)
        if source["reviewSha256"] != digest:
            raise ValueError("CACHE_REVIEW_MISMATCH")
        by_accession = {r["accession"]: r.get("pageHashes", []) for r in source["rows"]}
    elif not all(os.environ.get(k) for k in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY")):
        raise ValueError("MARKET_DATA_AUTH_REQUIRED")

    def pace(_request):
        time.sleep(0.35)  # below the Basic plan's 200 requests/minute

    results = []
    now = datetime.now(UTC)
    with httpx.Client(
        headers={}
        if cache
        else {
            "APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"],
            "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"],
        },
        timeout=30,
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [pace]},
    ) as c:
        for item in cohort:
            a = item["accession"]
            reader = archived_reader(cache.parent, by_accession.get(a, [])) if cache else read_pages
            try:
                row = sandbox_check(c, item, directory, reader, now)
                if cache and "pageHashes" in row and row["pageHashes"] != by_accession[a]:
                    raise ValueError("UNCONSUMED_CACHE_PAGES")
            except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
                row = dict(
                    state="MARKET_DATA_UNVERIFIED",
                    reason=str(exc) if type(exc) is ValueError else type(exc).__name__,
                )
            results.append(dict(accession=a, issuerCik=item["issuerCik"], **row))
    report = dict(
        profile="FREE_DELAYED_OPENING_REPLAY_V1",
        reviewSha256=digest,
        filed=filed,
        evidence="HISTORICAL_SIP",
        executionAuthority="NONE",
        simulatedFills=0,
        rows=results,
    )
    raw = json.dumps(report, sort_keys=True, indent=2).encode()
    path = directory / f"opening-replay-{sha256(raw).hexdigest()}.json"
    path.write_bytes(raw)
    return path, dict(Counter(r["state"] for r in results))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("review", type=Path)
    selection = p.add_mutually_exclusive_group(required=True)
    selection.add_argument("--filed")
    selection.add_argument(
        "--all-reviewed",
        action="store_true",
        help="Process all filing dates containing at least one single-class original match",
    )
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--from-cache", type=Path)
    args = p.parse_args()
    _, items = review_items(args.review)
    days = (
        sorted({r["filed"] for r in items if r["status"] == "EPS_AND_COVER_MATCH"})
        if args.all_reviewed
        else [args.filed]
    )
    for day in days:
        print(day, *run(args.review, day, args.output, args.from_cache))
