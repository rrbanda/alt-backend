from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from app.research.alt_mom import ET
from app.research.momentum_vintage import Packet, Vintage, development, inspect


def test_observation_that_was_only_effective_then_is_not_a_vintage(tmp_path):
    at = datetime(2022, 1, 7, 16, tzinfo=ET)
    h = sha256(b"record").hexdigest()
    (tmp_path / h).write_bytes(b"record")
    src = Vintage(
        kind="earnings",
        provider="example",
        sha256=h,
        publicationProof=h,
        effectiveFrom=at.date(),
        effectiveThrough=at.date(),
        publishedAt=at,
        retrievedAt=at + timedelta(days=2),
        method="ARCHIVED_PUBLICATION",
    )

    def missing(s):
        p = Packet(
            version="ALT_MOM_HISTORICAL_INPUT_V1", session=at.date(), decisionAt=at, sources=(s,)
        )
        return inspect(p, tmp_path, at=at, required={"earnings"})["missing"]

    assert not missing(src)
    assert missing(src.model_copy(update={"method": "DATED_REFERENCE"}))
    assert missing(src.model_copy(update={"publishedAt": at + timedelta(seconds=1)}))
    (tmp_path / h).write_bytes(b"revision")
    assert missing(src)
    with pytest.raises(ValueError, match="OUTSIDE_DEVELOPMENT"):
        development(at.date().replace(year=2024))
