import json
from datetime import date

import pytest
from fastapi import HTTPException

from app.config import settings
from app.services.session_scan import Batch, evaluate_batch, load
from examples.decision_packets import trading


def batch():
    p = trading(p1=True)
    e = {
        k: p[k]
        for k in (
            "instrument",
            "sourceRef",
            "releaseAt",
            "actual",
            "consensus",
            "priorSurprises",
            "bars",
            "marketCapAtRelease",
        )
    }
    e.update(
        symbol="A", asOf="2026-05-06T21:00:00Z", comparableBasis=True, eligibleCommonEquity=True
    )
    return dict(
        session="2026-05-06",
        source="fixture",
        universeComplete=True,
        evidenceClass="TEST_FIXTURE",
        events=[e],
    )


def test_does_not_replace_original_estimate_with_revision():
    b = batch()
    del b["events"][0]["consensus"][0]
    items, facts, incomplete = evaluate_batch(Batch.model_validate(b), "digest", "scope", "PAPER")
    assert incomplete and not items and not facts


def test_zero_matches_can_be_complete():
    b = batch()
    b["events"][0]["actual"] = "0.9"
    assert evaluate_batch(Batch.model_validate(b), "digest", "scope", "PAPER") == ([], {}, False)


def test_fixture_not_accepted_into_paper_archive(tmp_path, monkeypatch):
    (tmp_path / "2026-05-06.json").write_text(json.dumps(batch()))
    monkeypatch.setattr(settings, "PEAD_SCAN_ARCHIVE", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "paper")
    with pytest.raises(HTTPException) as err:
        load(date(2026, 5, 6))
    assert err.value.detail["error"] == "INVALID_SESSION_EXPORT"
