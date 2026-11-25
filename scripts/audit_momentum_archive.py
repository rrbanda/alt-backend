"""Read-only AR-001/004 replay of the source-backed daily scan funnel."""

import argparse
import json
from collections import Counter
from datetime import date, datetime
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path

from app.brokers.alpaca_paper import stamp
from app.research import alt_mom as m
from app.services.momentum_archive import Archive
from scripts.capture_momentum_session import calendar_rows, listing


def audit(path):
    raw = path.read_bytes()
    archive = Archive.model_validate_json(raw)
    b = archive.batch

    def blob(ref):
        data = (path.parent / "sources" / ref).read_bytes()
        if sha256(data).hexdigest() != ref:
            raise ValueError("SOURCE_DIGEST_MISMATCH")
        return data

    directory, bars, earn = (
        json.loads(blob(ref)) for ref in (b.universeRef, b.barsRef, b.earningsRef)
    )
    exported = json.loads(raw)["batch"]
    # The capture hashed datetimes before Pydantic serialized them to ISO Z.
    for sec in exported["securities"]:
        for k in ("knownAt", "earningsKnownAt"):
            sec[k] = str(datetime.fromisoformat(sec[k]))
    for series in [exported["spy"], *(s["bars"] for s in exported["securities"])]:
        for bar in series:
            bar["knownAt"] = datetime.fromisoformat(bar["knownAt"]).isoformat()
    full = json.dumps(
        [exported["spy"], exported["securities"]], sort_keys=True, separators=(",", ":")
    ).encode()
    if sha256(full).hexdigest() != bars["historiesDigest"]:
        raise ValueError("FULL_SERIES_DIGEST_CHANGED")
    names = set.union(
        *(listing(blob(ref), bool(j), b.session) for j, ref in enumerate(directory["directories"]))
    )
    pages = {
        d: calendar_rows(blob(ref), date.fromisoformat(d))
        for d, ref in earn["pages"].items()
        if d not in earn["unknown"]
    }
    dates = sorted(m.schedule(b.warmupStart, b.session))
    short_dates = [d for d in dates if d <= b.session][-21:]
    why = Counter()
    missing = []
    passed = []
    seen = set()
    short_rejected = 0
    source_pages = bars["audit"].get("shortPageRefs")
    for ref in source_pages or []:
        for ticker, items in json.loads(blob(ref)).items():
            if ticker in seen:
                raise ValueError("DUPLICATE_SHORT_HISTORY")
            seen.add(ticker)
            by_date = {stamp(x["t"]).astimezone(m.ET).date(): x for x in items}
            if not set(short_dates) <= by_date.keys():
                missing.append(ticker)
                continue
            x = [by_date[d] for d in short_dates]
            c = D(str(x[-1]["c"]))
            failures = [
                k
                for k, ok in [
                    ("PRICE", c >= 20),
                    ("NO_BREAKOUT", c >= max(D(str(r["h"])) for r in x[:-1]) * D("1.001")),
                    ("VOLUME", x[-1]["v"] * 20 >= D("1.25") * sum(r["v"] for r in x[:-1])),
                    ("LIQUIDITY", sum(D(str(r["c"])) * r["v"] for r in x[-20:]) >= 400000000),
                ]
                if not ok
            ]
            if failures:
                short_rejected += 1
                why.update(failures)
            else:
                passed.append(ticker)
    if (
        source_pages is not None
        and (seen != set(directory["eligible"]) or set(passed) != {s.ticker for s in b.securities})
    ) or any(
        directory["eligible"][s.ticker] != s.assetId
        or set(s.scheduledEarnings)
        != {date.fromisoformat(d) for d, syms in pages.items() if s.ticker in syms}
        for s in b.securities
    ):
        raise ValueError("SOURCE_EXPORT_MISMATCH")
    result = m.scan(b)
    rows = result["evaluated"]
    sma = sum(bar.close for bar in b.spy[-200:]) / 200
    return dict(
        session=str(b.session),
        decision=b.decisionAt.isoformat(),
        entrySession=result["entrySession"],
        archiveSha256=sha256(raw).hexdigest(),
        feed=bars["feed"],
        adjustment=bars["adjustment"],
        listed=len(names),
        mapped=len(directory["eligible"]),
        shortMissing=len(missing) if source_pages else bars["audit"]["missingShortHistory"],
        shortRejected=short_rejected if source_pages else bars["audit"]["shortWindowRejected"],
        shortReasons=dict(why) if source_pages else None,
        fullInput=len(b.securities),
        verified=sum(
            not set(r["reasons"])
            & {"BAR_COVERAGE_OR_VINTAGE_INVALID", "EARNINGS_UNKNOWN", "MEMBERSHIP_UNKNOWN"}
            for r in rows
        ),
        qualified=len(result["ranked"]),
        fullReasons=dict(Counter(k for r in rows for k in r["reasons"])),
        incompleteHistories=[(s.ticker, len(s.bars)) for s in b.securities if len(s.bars) != 252],
        regimeOnly=[r["ticker"] for r in rows if r["reasons"] == ["SPY_REGIME"]],
        earningsPages=len(pages),
        unknownEarnings=earn["unknown"],
        certifiedMaster=bool(directory.get("master")),
        spyBars=len(b.spy),
        close=str(b.spy[-1].close),
        sma200=str(sma),
        regime=b.spy[-1].close > sma,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archives", nargs="+", type=Path)
    for a in p.parse_args().archives:
        print(json.dumps(audit(a), sort_keys=True))
