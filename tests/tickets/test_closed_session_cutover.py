from datetime import UTC, datetime, timedelta

import pytest

from app.research.decisions import digest
from app.services import standing_sleeve as sleeve
from scripts.closed_session_cutover import closed_rows


@pytest.mark.parametrize(
    "change", ["none", "missing", "conflict", "native", "epoch", "stored_after"]
)
def test_completed_session_vs_after_close(change):
    first = datetime(2026, 11, 25, 14, 30, tzinfo=UTC)
    base = {"at": first.isoformat()}

    def record(at):
        return (
            sleeve.raw_id("scope", "desk", "account", base, at),
            dict(at=at.isoformat(), native="account", baselineRef=digest(base), holdings={}),
        )

    records = [record(first + timedelta(minutes=i)) for i in range(390)]
    after = first + timedelta(minutes=400)
    current = record(after)[1]
    snap = dict(at=after)
    if change == "missing":
        records.pop()
    if change == "conflict":
        records.append((records[-1][0], records[-1][1] | {"holdings": {"x": 1}}))
    if change == "native":
        records[0][1]["native"] = "other"
    if change == "epoch":
        records[0][1]["baselineRef"] = "wrong"
    if change == "stored_after":
        records.append(record(after))
    if change == "none":
        with pytest.raises(ValueError, match="INCOMPLETE_STANDING_SLEEVE_MINUTES"):
            sleeve.replay(base, [r[1] for r in records] + [current], snap, [])
        assert len(closed_rows(base, "scope", "desk", "account", records, snap)) == 390
    else:
        with pytest.raises(
            ValueError, match="INCOMPLETE_STANDING_SLEEVE_MINUTES|CONFLICTING_SESSION_MINUTE"
        ):
            closed_rows(base, "scope", "desk", "account", records, snap)
