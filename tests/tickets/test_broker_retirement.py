from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ops.portable import broker_retirement as guard


@pytest.mark.parametrize(
    "outcome",
    [200, 401, 403, 429, 503, "timeout", "wrong-account", "substitute", "changed-proof", "expired"],
)
def test_retirement_requires_same_previously_functioning_key_and_independent_401(outcome):
    calls = []
    old = ("fixture-old", "fixture-first")
    new = ("fixture-new", "fixture-second")

    def serve(r):
        assert str(r.url) == guard.PAPER_ACCOUNT and r.method == "GET"
        calls.append(r.headers["APCA-API-KEY-ID"])
        if calls == [old[0]]:
            return httpx.Response(200, json={"id": "fixture-native"})
        if calls[-1] == new[0]:
            return httpx.Response(
                200, json={"id": "other" if outcome == "wrong-account" else "fixture-native"}
            )
        if outcome == "timeout":
            raise httpx.ConnectTimeout("fixture")
        return httpx.Response(outcome)

    with httpx.Client(transport=httpx.MockTransport(serve)) as c:
        before = guard.witness_before(c, old, "fixture-native")
        now = datetime.now(UTC)
        binding = dict(
            approved_ref=guard.receipt_ref(before),
            window_start=now - timedelta(seconds=30),
            window_end=now + timedelta(minutes=5),
        )
        if outcome == "expired":
            binding["window_end"] = now
        if outcome == "changed-proof":
            before["at"] = (now - timedelta(seconds=5)).isoformat()
        if outcome == 401:
            proof = guard.witness_after(c, old, new, "fixture-native", before, **binding)
            assert proof["oldTag"] == before["oldTag"] and calls == [old[0], new[0], old[0], new[0]]
        else:
            with pytest.raises(ValueError):
                guard.witness_after(
                    c,
                    (old[0], "typo") if outcome == "substitute" else old,
                    new,
                    "fixture-native",
                    before,
                    **binding,
                )


@pytest.mark.parametrize("last_status", [200, 401, 503])
def test_same_identifier_secret_rotation_and_post_rejection_check(last_status):
    replies = iter([200, 200, 401, last_status])
    old = ("fixture-id", "fixture-old")
    new = (old[0], "fixture-renewed")

    def serve(req):
        status = next(replies)
        return httpx.Response(status, json={"id": "fixture-native"})

    with httpx.Client(transport=httpx.MockTransport(serve)) as c:
        prior = guard.witness_before(c, old, "fixture-native")
        now = datetime.now(UTC)
        args = dict(
            approved_ref=guard.receipt_ref(prior),
            window_start=now - timedelta(seconds=5),
            window_end=now + timedelta(minutes=2),
        )
        if last_status == 200:
            assert (
                guard.witness_after(c, old, new, "fixture-native", prior, **args)["beforeRef"]
                == args["approved_ref"]
            )
        else:
            with pytest.raises(ValueError, match="ACCOUNT_NOT_VERIFIED"):
                guard.witness_after(c, old, new, "fixture-native", prior, **args)
