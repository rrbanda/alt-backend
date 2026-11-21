from datetime import UTC, datetime
from decimal import Decimal as D
from hashlib import sha256
from stat import S_IMODE

import pytest

from scripts.paper_funding_history import activities, check, save_evidence


def test_cash_journal_ties_cash_without_certifying_settlement():
    rows = [
        dict(activity_type="JNLC", net_amount="100"),
        dict(activity_type="FILL", qty="2", price="10", side="buy"),
        dict(activity_type="FEE", net_amount="-.10"),
    ]
    result = check(rows, D("79.90"))
    assert result["cashMatchesMovementsFromZero"] and result["fundedCapacityUsd"] is None
    assert result["positiveDepositRecords"] == 0
    assert (
        check(rows + [dict(activity_type="CORRECTION")], D("79.90"))["cashMatchesMovementsFromZero"]
        is None
    )


async def test_repeated_or_corrected_activity_cannot_prove_coverage():
    async def stuck(*args, **kwargs):
        return [dict(id=str(i)) for i in range(100)]

    with pytest.raises(ValueError, match="REPEATED_ACTIVITY_PAGE"):
        await activities(stuck, datetime.now(UTC))

    async def changed(path, params, **kwargs):
        return [dict(id="1", net_amount="3")] if "page_token" in params else await stuck()

    with pytest.raises(ValueError, match="CORRECTION"):
        await activities(changed, datetime.now(UTC))


def test_evidence_file_is_private_and_content_addressed(tmp_path):
    h = save_evidence({"activity": []}, tmp_path)
    f = tmp_path / f"alpaca-activity-{h}.json"
    assert sha256(f.read_bytes()).hexdigest() == h and S_IMODE(f.stat().st_mode) == 0o600
