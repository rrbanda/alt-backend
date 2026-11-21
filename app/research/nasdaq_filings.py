"""AR-001: Nasdaq filing index + QuoteMedia original inline-XBRL, without EDGAR requests."""

import asyncio
import json
import re
from datetime import date, datetime
from hashlib import sha256
from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree as ET

from app.research.sec_yoy import Export, Fact, Filing


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read(url, limit):
    req = Request(
        url, headers={"User-Agent": "AlphaRadar filing research", "Accept-Encoding": "identity"}
    )
    with build_opener(NoRedirect()).open(req, timeout=15) as response:
        data = response.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("MIRROR_RESPONSE_SIZE")
    return data


def link(url, host, path, symbol, filed):
    u = urlsplit(url)
    q = parse_qs(u.query)
    if (
        u.scheme != "https"
        or u.netloc != host
        or u.path != path
        or u.fragment
        or q.get("symbol") != [symbol]
        or q.get("formType") != ["10-Q"]
        or q.get("dateFiled") != [filed.isoformat()]
        or not re.fullmatch(r"\d+", q["ref"][0])
    ):
        raise ValueError("MIRROR_FILING_BINDING")
    return q["ref"]


def parse_document(raw, cik, symbol, accession, filed, period):
    doc = raw.decode("utf-8")
    # Parse only bounded XBRL subtrees: the provider wraps several HTML documents.
    ns = "http://www.xbrl.org/2003/instance"

    def fragments(tag):
        for match in re.finditer(rf"<xbrli:{tag}\b[^>]*>.*?</xbrli:{tag}>", doc, re.S | re.I):
            if tag == "context" and re.search(r"<xbrli:(?:segment|scenario)\b", match[0], re.I):
                continue
            wrapper = f'<r xmlns:xbrli="{ns}" xmlns:xbrldi="http://xbrl.org/2006/xbrldi">'
            yield ET.fromstring(wrapper + match[0] + "</r>")[0]

    contexts = {}
    for node in fragments("context"):
        if (
            node.findtext("{*}entity/{*}identifier") != cik
            or node.find("{*}entity/{*}segment") is not None
            or node.find("{*}scenario") is not None
        ):
            continue
        key = node.attrib["id"]
        value = (node.findtext("{*}period/{*}startDate"), node.findtext("{*}period/{*}endDate"))
        if key in contexts and contexts[key] != value:
            raise ValueError("AMBIGUOUS_CONTEXT")
        contexts[key] = value
    units = {
        n.attrib["id"]
        for n in fragments("unit")
        if [x.text for x in n.findall("{*}divide/{*}unitNumerator/{*}measure")] == ["iso4217:USD"]
        and [x.text for x in n.findall("{*}divide/{*}unitDenominator/{*}measure")]
        == ["xbrli:shares"]
    }
    fields = {}
    facts = set()
    for m in re.finditer(r"<ix:(nonNumeric|nonFraction)\b([^>]*?)>(.*?)</ix:\1>", doc, re.S | re.I):
        attrs = {k.lower(): unescape(v) for k, v in re.findall(r'([\w:-]+)="([^"]*)"', m[2])}
        key = attrs.get("name")
        val = " ".join(unescape(re.sub(r"<[^>]*>", "", m[3])).split())
        if key in {
            "dei:DocumentType",
            "dei:DocumentFiscalPeriodFocus",
            "dei:DocumentPeriodEndDate",
            "dei:TradingSymbol",
            "dei:EntityCentralIndexKey",
        }:
            fields.setdefault(key, set()).add(val)
        if key != "us-gaap:EarningsPerShareDiluted" or attrs.get("unitref") not in units:
            continue
        dates = contexts.get(attrs.get("contextref"))
        if not dates or not all(dates):
            continue
        if (
            attrs.get("scale", "0") != "0"
            or attrs.get("sign", "") not in {"", "-"}
            or attrs.get("format", "") not in {"", "ixt:num-dot-decimal"}
            or not re.fullmatch(r"\d+(?:\.\d+)?", val)
        ):
            raise ValueError("UNSUPPORTED_EPS_FORMAT")
        facts.add((*dates, attrs.get("sign", "") + val))
    if (
        fields.get("dei:DocumentType") != {"10-Q"}
        or symbol not in fields.get("dei:TradingSymbol", set())
        or {x.zfill(10) for x in fields.get("dei:EntityCentralIndexKey", set())} != {cik}
    ):
        raise ValueError("FILING_IDENTITY_MISMATCH")
    (quarter,) = fields["dei:DocumentFiscalPeriodFocus"]
    (end,) = fields["dei:DocumentPeriodEndDate"]
    try:
        end = date.fromisoformat(end)
    except ValueError:
        end = datetime.strptime(end, "%B %d, %Y").date()
    if end != period:
        raise ValueError("REPORT_PERIOD_MISMATCH")
    return Filing(
        cik=cik,
        symbol=symbol,
        accession=accession,
        filed=filed,
        reportEnd=end,
        form="10-Q",
        quarter=quarter,
        tag="us-gaap:EarningsPerShareDiluted",
        unit="USD/shares",
        facts=[Fact(start=a, end=b, val=v) for a, b, v in sorted(facts)],
    )


def issuer(cik, symbol, day):
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", symbol):
        raise ValueError("INVALID_SYMBOL")
    hashes = []
    filings = []
    last = None
    total = None
    offset = 0
    while offset < 1000:
        params = {"limit": 5} if not offset else {"limit": 5, "offset": offset}
        raw = read(
            f"https://api.nasdaq.com/api/company/{symbol}/sec-filings?" + urlencode(params),
            2_000_000,
        )
        hashes.append(sha256(raw).hexdigest())
        data = json.loads(raw)["data"]
        if data["symbol"] != symbol:
            raise ValueError("INDEX_SYMBOL_MISMATCH")
        count = int(data["totalRecords"])
        rows = data["rows"]
        if total is not None and total != count:
            raise ValueError("INDEX_CHANGED")
        total = count
        if not isinstance(rows, list) or len(rows) != min(5, count - offset):
            raise ValueError("INDEX_INCOMPLETE")
        for row in rows:
            filed = datetime.strptime(row["filed"], "%m/%d/%Y").date()
            if last and filed > last:
                raise ValueError("INDEX_ORDER_CHANGED")
            last = filed
            if filed != day or row["formType"] != "10-Q":
                continue
            html, xbrl = (row["view"][k] for k in ("htmlLink", "xbrLink"))
            if link(html, "app.quotemedia.com", "/data/downloadFiling", symbol, day) != link(
                xbrl, "api.quotemedia.com", "/supplement/filings/index.php", symbol, day
            ):
                raise ValueError("FILING_LINK_CONFLICT")
            index = read(xbrl, 16 * 1024 * 1024)
            (acc,) = set(
                re.findall(rb"https://xbrl\.quotemedia\.com/jsxbrl\?id=(\d{10}-\d{2}-\d{6})", index)
            )
            document = read(html, 16 * 1024 * 1024)
            hashes.extend(sha256(b).hexdigest() for b in (index, document))
            filings.append(
                parse_document(
                    document,
                    cik,
                    symbol,
                    acc.decode(),
                    day,
                    datetime.strptime(row["period"], "%m/%d/%Y").date(),
                )
            )
        offset += len(rows)
        if offset == count or (last and last < day):
            return filings, hashes
    raise ValueError("INDEX_COVERAGE_LIMIT")


async def fetch(issuers, day):
    rows = []
    hashes = []
    for cik, symbol in sorted(issuers.items()):
        filings, refs = await asyncio.to_thread(issuer, cik, symbol, day)
        rows.extend(filings)
        hashes.extend(refs)
    return Export(filings=rows), sha256(json.dumps(hashes).encode()).hexdigest()
