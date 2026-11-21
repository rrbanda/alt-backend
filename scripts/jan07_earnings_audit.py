"""AR-001/006: frozen pilot roster, seven-session earnings audit, no order transport."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app.research.alt_mom import schedule
from scripts.capture_momentum_session import put
from scripts.review_pit_pilot import review

# Date-only means the publisher did not specify an hour; never infer midnight.
RELEASES = {
    "BK": (
        "2021-11-12",
        "2022-01-18",
        "https://www.bny.com/corporate/global/en/about-us/newsroom/press-release/bny-mellon-to-report-fourth-quarter-2021-results-on-january-18-2022-130238.html",
    ),
    "WFC": (
        "2022-01-07T08:00:00-05:00",
        "2022-01-14",
        "https://investor.wedbush.com/wedbush/article/bizwire-2022-1-7-wells-fargo-to-announce-fourth-quarter-2021-earnings-on-jan-14-2022",
    ),
    "PNC": (
        "2021-12-09T08:18:00-05:00",
        "2022-01-18",
        "https://investor.pnc.com/news-events/financial-press-releases/detail/378/the-pnc-financial-services-group-announces-fourth-quarter",
    ),
    "TFC": (
        "2021-12-15",
        "2022-01-18",
        "https://ir.truist.com/2021-12-15-Truist-announces-fourth-quarter-2021-earnings-call-details",
    ),
    "STT": (
        "2022-01-04",
        "2022-01-19",
        "https://investors.statestreet.com/investor-news-events/press-releases/news-details/2022/State-Street-Corporation-Announces-Date-for-Release-of-Fourth-Quarter-and-Full-Year-2021-Financial-Results-and-Conference-Call-Webcast-01-04-2022/default.aspx",
    ),
    "MTB": (
        "2021-12-21",
        "2022-01-20",
        "https://newsroom.mtb.com/2021-12-21-M-T-Bank-Corporation-Announces-Fourth-Quarter-Full-Year-2021-Earnings-Conference-Call",
    ),
    "ASB": (
        "2021-12-22T16:30:00-05:00",
        "2022-01-20",
        "https://www.prnewswire.com/news-releases/associated-banc-corp-to-announce-fourth-quarter-2021-earnings-and-hold-conference-call-on-january-20-2022-301450122.html",
    ),
    "EWBC": (
        "2022-01-05",
        "2022-01-27",
        "https://investor.eastwestbank.com/press-releases/press-release/2022/East-West-Bancorp-Announces-Date-for-Fourth-Quarter-and-Full-Year-2021-Financial-Results-bef30008c/default.aspx",
    ),
}
ROOT = Path.home() / ".local/share/alpharadar/research/alt-mom-pit-sample-v1"


def capture(ticker):
    # A discovery query, never negative evidence about an earnings date.
    url = "https://web.archive.org/cdx/search/cdx?" + urlencode(
        {
            "url": f"nasdaq.com/market-activity/stocks/{ticker.lower()}/earnings",
            "from": "20220101",
            "to": "20220107210000",
            "output": "json",
            "filter": "statuscode:200",
            "fl": "timestamp,original,digest",
            "limit": "100",
        }
    )
    result = dict(symbol=ticker, index=url, retrievedAt=datetime.now(UTC).isoformat())
    for label, link in [("index", url)] + (
        [("issuer", RELEASES[ticker][2])] if ticker in RELEASES else []
    ):
        try:
            with urlopen(Request(link, headers={"User-Agent": "Mozilla/5.0"}), timeout=12) as f:
                raw = f.read(8_000_001)
            if len(raw) > 8_000_000:
                raise ValueError("SOURCE_TOO_LARGE")
            key = sha256(raw).hexdigest()
            put(ROOT / key, raw)
            result[label + "Hash"] = key
            if label == "index":
                result["captures"] = json.loads(raw)[1:]
        except (ValueError, OSError) as exc:
            result[label + "Error"] = type(exc).__name__
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--capture", action="store_true")
    cli.add_argument("--manifest")
    args = cli.parse_args()
    names = review(ROOT)["technicalPass"]
    if args.capture:
        with ThreadPoolExecutor(max_workers=4) as pool:
            records = list(pool.map(capture, names))
        raw = json.dumps(records, sort_keys=True).encode()
        h = sha256(raw).hexdigest()
        put(ROOT / h, raw)
    else:
        h = args.manifest
        if not h or len(h) != 64:
            cli.error("supply saved --manifest SHA256")
        raw = (ROOT / h).read_bytes()
        if sha256(raw).hexdigest() != h:
            raise ValueError("MANIFEST_CHANGED")
        records = json.loads(raw)
    if names != [r["symbol"] for r in records]:
        raise ValueError("ROSTER_CHANGED")
    day = date(2022, 1, 7)
    window = [d.isoformat() for d in sorted(schedule(day, day)) if d > day][:7]
    rows = []
    for rec in records:
        for k in ("indexHash", "issuerHash"):
            if k in rec and sha256((ROOT / rec[k]).read_bytes()).hexdigest() != rec[k]:
                raise ValueError("SOURCE_CHANGED")
        s = rec["symbol"]
        pub, scheduled, source = RELEASES.get(s, (None, None, None))
        rows.append(
            rec
            | dict(
                publication=pub,
                scheduled=scheduled,
                source=source,
                status="FAIL" if scheduled in window else "UNKNOWN",
                reason="IN_WINDOW_ISSUER_NOTICE"
                if scheduled in window
                else "OUTSIDE_WINDOW_NOTICE_WITHOUT_COMPLETE_REVISION_HISTORY"
                if scheduled
                else "NO_VERIFIED_CALENDAR_COVERAGE",
            )
        )
    print(
        json.dumps(
            dict(
                manifest=h,
                window=window,
                rows=rows,
                eligibleRanking=None,
                verifiedEligible=[],
                quoteRequests=[],
                executableEntry=None,
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
