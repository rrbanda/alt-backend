"""AR-001: preserve what the issuer-news source actually returned."""

from collections import Counter
from datetime import timedelta

from fastapi import HTTPException

from app.brokers import alpaca_paper as market
from app.research.decisions import digest


async def review(symbol, at):
    start = at - timedelta(days=1)
    diagnostic = dict(
        start=start.isoformat(),
        end=at.isoformat(),
        returned=None,
        eligible=0,
        exclusions={},
        outcome="NEWS_SOURCE_FAILED",
    )
    try:
        reply = await market.read(
            "/news",
            dict(
                symbols=symbol,
                start=start.isoformat(),
                end=at.isoformat(),
                sort="desc",
                limit=5,
                include_content="false",
            ),
            market=True,
            version="v1beta1",
        )
    except HTTPException:
        return [], diagnostic
    rows = reply.get("news") if isinstance(reply, dict) else None
    if not isinstance(rows, list) or len(rows) > 5:
        return [], diagnostic | {"outcome": "NEWS_SOURCE_RESPONSE_INVALID"}
    evidence = []
    exclusions = Counter()
    for r in rows:
        try:
            created, updated = map(market.stamp, (r["created_at"], r["updated_at"]))
            if not isinstance(r["symbols"], list) or not r.get("id"):
                raise ValueError()
            if not start <= created <= updated <= at:
                exclusions["OUTSIDE_TIME_WINDOW"] += 1
            elif symbol not in r["symbols"]:
                exclusions["ISSUER_NOT_TAGGED"] += 1
            elif not isinstance(r.get("headline"), str) or not r["headline"].strip():
                exclusions["HEADLINE_MISSING"] += 1
            else:
                ref = "news:" + digest(
                    [r["id"], updated.isoformat(), r["headline"], r.get("summary")]
                )
                evidence.append(
                    dict(
                        ref=ref,
                        observedAt=updated.isoformat(),
                        excerpt=f"Issuer ticker: {symbol}. Headline: {r['headline']}. Summary: {r.get('summary') or ''}"[
                            :4000
                        ],
                    )
                )
        except (HTTPException, ValueError, KeyError, TypeError):
            # Preserve the existing fail-closed behavior for malformed provider records.
            return [], diagnostic | dict(returned=len(rows), outcome="NEWS_SOURCE_RESPONSE_INVALID")
    return evidence, diagnostic | dict(
        returned=len(rows),
        eligible=len(evidence),
        exclusions=dict(exclusions),
        outcome="NEWS_ELIGIBLE"
        if evidence
        else "NEWS_FILTERED_OUT"
        if rows
        else "NEWS_NONE_RETURNED",
    )
