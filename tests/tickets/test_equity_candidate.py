import json
from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest

from app.research.alt_mom import ET
from app.research.decisions import digest
from app.services import equity_candidate as candidate
from app.services.momentum_risk import flows_and_inventory, loss_marks


def exhibit():
    op = datetime(2026, 11, 2, 9, 30, tzinfo=ET)
    close = op.replace(hour=16, minute=0)
    stamps = list(range(int(op.timestamp()), int(close.timestamp()) + 1, 60))

    def posting(key, kind, usd):
        return dict(
            id=key,
            activity_type=kind,
            net_amount=usd,
            date="2026-11-02",
            status="executed",
            currency="USD",
        )

    rows = [
        posting("fund", "CSD", "1000"),
        posting("more", "CSD", "100"),
        posting("fee", "FEE", "-1"),
        dict(
            id="buy",
            order_id="our-buy",
            activity_type="FILL",
            symbol="EX",
            side="buy",
            qty="2",
            price="10",
            transaction_time=(op + timedelta(minutes=1)).isoformat(),
        ),
    ]
    native = "fixture"
    page = dict(
        start=op.isoformat(),
        end=close.isoformat(),
        minutes=stamps,
        equity=["2000"] * len(stamps),
        flows=[{} for _ in stamps],
    )
    bars = [
        dict(t=(op + timedelta(minutes=i)).isoformat(), c="12" if i > 0 else "10")
        for i in range(len(stamps))
    ]
    bundle = dict(
        sourceAccount=native,
        activities=rows,
        corporateActions={"next_page_token": None},
        brokerSample=dict(
            native=native,
            start=close.isoformat(),
            end=close.isoformat(),
            account=dict(
                id=native,
                created_at=(op - timedelta(days=1)).isoformat(),
                cash="1079",
                equity="1103",
            ),
            positions=[
                dict(
                    asset_id="ex",
                    symbol="EX",
                    side="long",
                    current_price="12",
                    market_value="24",
                    qty="2",
                    avg_entry_price="10",
                )
            ],
            orders=[],
        ),
        history=[dict(account=native, page=page)],
        bars=[dict(bars=dict(EX=bars), next_page_token=None)],
    )
    postings = {
        key: dict(sourceRef="test-only", effectiveAt=(op + timedelta(minutes=m)).isoformat())
        for key, m in (("fund", 0), ("more", 2), ("fee", 3))
    }
    return bundle, postings, op


def test_release_overlays_reviewed_prefix_without_changing_original(tmp_path, monkeypatch):
    bundle, postings, op = exhibit()
    scope, desk, n = "test", "desk", "fixture"
    rows = bundle["activities"]
    raw = [("2026-11-02", bundle["history"][0]["page"])]
    assert candidate.reviewed_pages(scope, desk, n, op, raw, rows) == (raw, None)
    unresolved = candidate.build(bundle, "original", scope, desk)
    assert "POSTING_TIME_UNRESOLVED" in unresolved["blockers"]
    doc = candidate.build(bundle, "original", scope, desk, postings)
    assert doc["blockers"] == []
    f = tmp_path / "reviewed.json"
    f.write_text(json.dumps(doc))
    f.chmod(0o600)
    ref = digest(doc)
    monkeypatch.setitem(
        candidate.RELEASES,
        (scope, desk, n),
        candidate.Release(ref, f, "fixture-review", op, op + timedelta(days=1)),
    )
    pages, released = candidate.reviewed_pages(scope, desk, n, op, raw, rows)
    assert released == ref
    assert raw[0][1]["equity"][0] == "2000"
    assert pages[0][1]["equity"][:4] == ["1000", "1000", "1104", "1103"]
    marks = loss_marks(pages, flows_and_inventory(rows)[0], D("1103"))
    assert D(marks["peakEquity"]) == 1104 and D(marks["startingEquity"]) == 1000
    with pytest.raises(ValueError, match="EXPIRED"):
        candidate.reviewed_pages(scope, desk, n, op + timedelta(days=1), raw, rows)
    with pytest.raises(ValueError, match="ACTIVITY_CHANGED"):
        candidate.reviewed_pages(scope, desk, n, op, raw, rows[1:])
    f.write_text(json.dumps(unresolved))
    with pytest.raises(ValueError, match="CERTIFICATION_MISMATCH"):
        candidate.reviewed_pages(scope, desk, n, op, raw, rows)


def test_cannot_interpolate_missing_price_or_minute():
    bundle, postings, _ = exhibit()
    bundle["bars"][0]["bars"]["EX"].pop(1)
    assert (
        "MISSING_HISTORICAL_MARK"
        in candidate.build(bundle, "original", "s", "d", postings)["blockers"]
    )
    bundle["history"][0]["page"]["minutes"].pop()
    with pytest.raises(ValueError, match="MINUTE_GAP"):
        candidate.build(bundle, "original", "s", "d", postings)
