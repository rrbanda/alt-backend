import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from app.research import sec_study, sec_yoy


def test_event_study_excludes_filing_day_move_and_keeps_missing_session_unknown():
    filing = sec_yoy.Export.model_validate_json(
        Path("examples/data/sec-yoy/2025-05-02.json").read_bytes()
    ).filings[0]
    # Synthetic tape for independent arithmetic, not historical market prices.
    day = filing.filed
    days = []
    while len(days) < 21:
        if day.weekday() < 5 and day.isoformat() != "2025-05-26":
            days.append(day.isoformat())
        day += timedelta(days=1)
    prices = [
        dict(
            cik=filing.cik,
            session=d,
            open="100",
            close="110" if i == 20 else "100",
            benchmarkOpen="200",
            benchmarkClose="204" if i == 20 else "200",
        )
        for i, d in enumerate(days)
    ]
    prices[0]["open"] = "50"
    study = dict(
        sourceRef="EDGAR",
        marketSourceRef="synthetic",
        calendar=days,
        filings=[filing.model_dump(mode="json")],
        prices=prices,
    )
    job = SimpleNamespace(
        id="trial",
        registry_id="reg",
        terms=dict(datasetDigest="a" * 64, parameterDigest="b" * 64, window="DEVELOPMENT"),
    )
    _, r = sec_study.report(job, json.dumps(study))
    assert (
        Decimal(r["gates"][0]["value"]) == Decimal("0.08")
        and r["strategyVersion"] == sec_yoy.VERSION
    )
    assert r["windows"][0]["trades"] == 0
    del prices[5]
    _, r = sec_study.report(job, json.dumps(study))
    assert r["gates"][0]["value"] is None and r["assignedStatus"] == "INSUFFICIENT_DATA"
