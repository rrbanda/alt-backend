"""AR-001/006: capture a prospective close using Nasdaq listing/calendar and Alpaca SIP reads."""

import argparse
import asyncio
import csv
import json
import os
import re
import tempfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
from urllib.request import Request, urlopen

from app.brokers import alpaca_paper as market
from app.research.alt_mom import ET, schedule


def fetch(url):
    with urlopen(
        Request(
            url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json,text/plain,*/*"}
        ),
        timeout=15,
    ) as r:
        raw = r.read(4_000_001)
    if len(raw) > 4_000_000:
        raise ValueError("OVERSIZED_NASDAQ_RESPONSE")
    return raw


def listing(raw, other, day):
    lines = raw.decode("utf-8-sig").splitlines()
    footer = re.fullmatch(r"File Creation Time: (\d{8})(\d{2}):(\d{2})\|+", lines[-1])
    if not footer or datetime.strptime(footer[1], "%m%d%Y").date() != day:
        raise ValueError("DATED_DIRECTORY_REQUIRED")
    out = set()
    for row in csv.DictReader(lines[:-1], delimiter="|"):
        s = row["ACT Symbol" if other else "Symbol"]
        name = row["Security Name"].lower()
        if (
            row["Test Issue"] == "N"
            and row["ETF"] == "N"
            and re.search(r"\b(common (stock|shares)|ordinary shares?)\b", name)
            and not re.search(
                r"\b(depositary|depositors|preferred|warrants?|rights?|units?|notes?|fund|etn)\b",
                name,
            )
            and re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", s)
        ):
            out.add(s)
    return out


def calendar_rows(raw, day):
    r = json.loads(raw)
    data = r["data"]
    if (
        r["status"]["rCode"] != 200
        or datetime.strptime(data["asOf"], "%a, %b %d, %Y").date() != day
        or not isinstance(data.get("rows"), list)
    ):
        raise ValueError("EARNINGS_DAY_UNVERIFIED")
    return {row["symbol"] for row in data["rows"]}


def encode(obj):
    return json.dumps(obj, default=str, sort_keys=True, separators=(",", ":")).encode()


def put(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                if path.read_bytes() != raw:
                    raise ValueError("ARCHIVE_ALREADY_FROZEN")
        finally:
            tmp.unlink(missing_ok=True)


async def capture(day, root, *, broker_read=None, public_fetch=None):
    broker_read = broker_read or market.read
    public_fetch = public_fetch or fetch
    start = datetime.now(UTC)
    cal = schedule(day - timedelta(days=430), day)
    past = [d for d in cal if d <= day][-252:]
    future = [d for d in cal if d > day][:7]
    if not (
        day == start.astimezone(ET).date() and day in cal and cal[day] < start and len(past) == 252
    ):
        raise ValueError("SAME_SESSION_AFTER_CLOSE_ONLY")
    dest = root / (str(day) + ".json")
    if dest.exists():
        return {"session": str(day), "state": "ALREADY_CAPTURED"}

    def keep(raw):
        h = sha256(raw).hexdigest()
        put(root / "sources" / h, raw)
        return h

    raw = await asyncio.gather(
        *(
            asyncio.to_thread(
                public_fetch, "https://www.nasdaqtrader.com/dynamic/SymDir/" + name + ".txt"
            )
            for name in ("nasdaqlisted", "otherlisted")
        )
    )
    names = listing(raw[0], False, day) | listing(raw[1], True, day)
    directory = [keep(x) for x in raw]
    assets = await broker_read(
        "/assets", dict(asset_class="us_equity", status="active"), shape=list
    )
    native = {
        a["symbol"]: a["id"]
        for a in assets
        if a["symbol"] in names
        and a["tradable"] is True
        and a["status"] == "active"
        and a["class"] == "us_equity"
        and a["exchange"] in {"NASDAQ", "NYSE", "AMEX", "ARCA", "BATS", "NYSEAMERICAN"}
    }
    universe_at = datetime.now(UTC)
    master_root = os.environ.get("ALT_MOM_MASTER_DIR")
    master_key = os.environ.get("ALT_MOM_MASTER_PUBLIC_KEY")
    master_ref = None
    if master_root or master_key:
        from app.services.swing_universe import load, reconcile

        if not master_root or not master_key:
            raise ValueError("MASTER_BINDING_INCOMPLETE")
        master, raw_master, sig = load(master_root, master_key, day, cal[day], universe_at)
        # Use the complete broker directory (includes inactive US equities).
        all_assets = await broker_read("/assets", dict(asset_class="us_equity"), shape=list)
        native, excluded = reconcile(master, all_assets, past[0])
        if not names <= ({r.symbol for r in master.listings}):
            raise ValueError("UNRESOLVED_DIRECTORY_DIFFERENCE")
        master_ref = keep(
            encode(
                dict(
                    master=keep(raw_master),
                    signature=keep(sig),
                    nativeDirectory=keep(encode(all_assets)),
                    exclusions=excluded,
                )
            )
        )
        universe_at = datetime.now(UTC)
    universe_ref = keep(
        encode(
            dict(directories=directory, master=master_ref, eligible=native, observedAt=universe_at)
        )
    )
    earnings = {}
    news_refs = {}
    unavailable = []
    for d in future:
        try:
            data = await asyncio.to_thread(
                public_fetch, "https://api.nasdaq.com/api/calendar/earnings?date=" + str(d)
            )
            news_refs[str(d)] = keep(data)
            for s in calendar_rows(data, d):
                earnings.setdefault(s, []).append(str(d))
        except (OSError, TypeError, KeyError, ValueError):
            unavailable.append(str(d))
    eat = datetime.now(UTC)
    earn_ref = keep(encode(dict(pages=news_refs, unknown=unavailable, observedAt=eat)))

    async def bars(syms, days):
        args = dict(
            symbols=",".join(syms),
            start=str(days[0]) + "T00:00:00Z",
            end=cal[day].isoformat(),
            feed="sip",
            timeframe="1Day",
            adjustment="split",
            asof=str(day),
            limit=10000,
        )
        series = {s: {} for s in syms}
        tokens = set()
        for _ in range(15):
            result = await broker_read("/stocks/bars", args, market=True)
            for s, rows in (result["bars"] or {}).items():
                for row in rows:
                    d = market.stamp(row["t"]).astimezone(ET).date()
                    if d in series[s]:
                        raise ValueError("DUPLICATE_DAILY_BAR")
                    series[s][d] = row
            token = result.get("next_page_token")
            if not token:
                return series
            if token in tokens:
                break
            tokens.add(token)
            args["page_token"] = token
        raise ValueError("INCOMPLETE_DAILY_BARS")

    # Exact short-window gates cheaply reject known nonqualifiers before fetching full histories.
    symbols = sorted(native)
    candidates = []
    rejected = 0
    missing = []
    short_pages = []
    for off in range(0, len(symbols), 90):
        short = await bars(symbols[off : off + 90], past[-21:])
        short_pages.append(
            keep(encode({s: [rows[d] for d in sorted(rows)] for s, rows in short.items()}))
        )
        for s, rows in short.items():
            if any(d not in rows for d in past[-21:]):
                missing.append(s)
                continue
            from app.research.alt_mom import Bar, check_bars

            observed = datetime.now(UTC)
            verified = [
                Bar(
                    session=d,
                    knownAt=observed,
                    open=rows[d]["o"],
                    high=rows[d]["h"],
                    low=rows[d]["l"],
                    close=rows[d]["c"],
                    volume=rows[d]["v"],
                )
                for d in past[-21:]
            ]
            check_bars(verified, past[-21:], cal, observed)
            x = rows[day]
            c = D(str(x["c"]))
            prev = [rows[d] for d in past[-21:-1]]
            if (
                c >= 20
                and c >= max(D(str(r["h"])) for r in prev) * D("1.001")
                and D(x["v"]) * 20 >= D("1.25") * sum(r["v"] for r in prev)
                and sum(D(str(rows[d]["c"])) * rows[d]["v"] for d in past[-20:]) >= 400000000
            ):
                candidates.append(s)
            else:
                rejected += 1
    securities = []
    spy = None
    for off in range(0, len(candidates) + 1, 32):
        full = await bars((["SPY"] + candidates)[off : off + 32], past)
        for s, rows in full.items():
            seen = datetime.now(UTC)
            history = [
                dict(
                    session=str(d),
                    knownAt=seen.isoformat(),
                    open=str(x["o"]),
                    high=str(x["h"]),
                    low=str(x["l"]),
                    close=str(x["c"]),
                    volume=x["v"],
                )
                for d, x in sorted(rows.items())
                if d in cal and d in past
            ]
            if s == "SPY":
                spy = history
                continue
            securities.append(
                dict(
                    assetId=native[s],
                    ticker=s,
                    kind="COMMON_STOCK",
                    usListed=True,
                    knownAt=universe_at,
                    earningsKnownAt=eat,
                    earningsCoverageThrough=day if unavailable else future[-1],
                    scheduledEarnings=earnings.get(s, []),
                    bars=history,
                )
            )
    if not spy or len(spy) != 252:
        raise ValueError("BENCHMARK_HISTORY_INCOMPLETE")
    end = datetime.now(UTC)
    if end.astimezone(ET).date() != day:
        raise ValueError("CAPTURE_CROSSED_SESSION_DATE")
    audit = dict(
        session=str(day),
        observedAt=end.isoformat(),
        classifiedListings=len(names),
        mapped=len(native),
        shortWindowRejected=rejected,
        missingShortHistory=len(missing),
        missingShortSymbols=missing,
        shortPageRefs=short_pages,
        masterRef=master_ref,
        passedShortScreen=len(candidates),
        unknownEarningsDays=unavailable,
    )
    batch = dict(
        session=str(day),
        decisionAt=end,
        warmupStart=str(past[0]),
        universeAsOf=universe_at,
        universeRef=universe_ref,
        earningsRef=earn_ref,
        barsRef=keep(
            encode(
                dict(
                    audit=audit,
                    feed="sip",
                    adjustment="split",
                    historiesDigest=sha256(encode([spy, securities])).hexdigest(),
                )
            )
        ),
        adjustment="POINT_IN_TIME_SPLIT_CONSISTENT",
        spy=spy,
        securities=securities,
    )
    from app.services.momentum_archive import Archive

    parsed = Archive.model_validate_json(
        encode(
            dict(
                batch=batch,
                evidenceClass="PROVIDER_ARCHIVE",
                universeComplete=bool(
                    master_ref
                    and not missing
                    and not unavailable
                    and len(native) == rejected + len(candidates)
                    and len(securities) == len(candidates)
                    and all(len(s["bars"]) == len(past) for s in securities)
                ),
            )
        )
    )
    put(dest, parsed.model_dump_json().encode())
    return audit


async def refresh_events(day, root, *, broker_read=None, public_fetch=None):
    broker_read = broker_read or market.read
    public_fetch = public_fetch or fetch
    """Keep dated revision receipts for the operational monitor and replay supplier."""
    if datetime.now(ET).date() != day:
        raise ValueError("PROSPECTIVE_EVENTS_ONLY")

    def keep(raw):
        h = sha256(raw).hexdigest()
        put(root / "sources" / h, raw)
        return h

    pages = {}
    symbols = {}
    unknown = []
    for d in list(schedule(day, day))[:8]:
        try:
            raw = await asyncio.to_thread(
                public_fetch, "https://api.nasdaq.com/api/calendar/earnings?date=" + str(d)
            )
            pages[str(d)] = keep(raw)
            symbols[str(d)] = sorted(calendar_rows(raw, d))
        except (TypeError, KeyError, OSError, ValueError):
            unknown.append(str(d))
    at = datetime.now(UTC).isoformat()
    ref = keep(encode(dict(observedAt=at, pages=pages, symbols=symbols, unknown=unknown)))
    pointer = root / "earnings-latest.json"
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as f:
        f.write(encode(dict(digest=ref)))
        f.flush()
        os.fsync(f.fileno())
        tmp = Path(f.name)
    os.replace(tmp, pointer)
    next_session = next(d for d in schedule(day, day) if d > day)
    args = dict(start=str(day), end=str(next_session), limit=1000)
    refs = []
    tokens = set()
    for _ in range(20):
        data = await broker_read("/corporate-actions", args, market=True, version="v1")
        if not isinstance(data.get("corporate_actions"), dict):
            raise ValueError("CORPORATE_ACTION_FEED_UNKNOWN")
        refs.append(keep(encode(data)))
        token = data.get("next_page_token")
        if not token:
            break
        if token in tokens:
            raise ValueError("DUPLICATE_ACTION_PAGE")
        tokens.add(token)
        args["page_token"] = token
    else:
        raise ValueError("ACTION_COVERAGE_UNKNOWN")
    action_ref = keep(
        encode(
            dict(
                session=str(day),
                through=str(next_session),
                observedAt=datetime.now(UTC).isoformat(),
                pages=refs,
            )
        )
    )
    put(root / "action-index" / str(day) / action_ref, encode(dict(digest=action_ref)))
    return dict(
        earningsDigest=ref, unknown=unknown, corporateActionDigest=action_ref, actionPages=len(refs)
    )


async def daily(root, **reads):
    while True:
        now = datetime.now(UTC)
        d = now.astimezone(ET).date()
        cal = schedule(d, d)
        if d in cal and now >= cal[d] - timedelta(hours=6, minutes=35):
            try:
                await refresh_events(d, root, **reads)
            except Exception as exc:
                print("MOMENTUM_EVENT_REFRESH_UNAVAILABLE", type(exc).__name__, flush=True)
            if now >= cal[d] + timedelta(minutes=15):
                try:
                    await capture(d, root, **reads)
                except Exception as exc:
                    print("MOMENTUM_CAPTURE_UNAVAILABLE", type(exc).__name__, flush=True)
        await asyncio.sleep(600)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("session", type=date.fromisoformat)
    p.add_argument("directory", type=Path)
    p.add_argument("--watch", action="store_true")
    p.add_argument("--events", action="store_true")
    a = p.parse_args()
    if a.watch:
        asyncio.run(daily(a.directory))
    else:
        print(
            json.dumps(
                asyncio.run((refresh_events if a.events else capture)(a.session, a.directory)),
                sort_keys=True,
            )
        )
