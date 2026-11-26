import httpx
import pytest

from ops.portable import broker_retirement as guard


@pytest.mark.parametrize(
    "outcome", [200, 401, 403, 429, 503, "timeout", "wrong-account", "substitute"]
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
        if outcome == 401:
            proof = guard.witness_after(c, old, new, "fixture-native", before)
            assert proof["oldTag"] == before["oldTag"] and calls == [old[0], new[0], old[0], new[0]]
        else:
            with pytest.raises(ValueError):
                guard.witness_after(
                    c,
                    (old[0], "typo") if outcome == "substitute" else old,
                    new,
                    "fixture-native",
                    before,
                )
