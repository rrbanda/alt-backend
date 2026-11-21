"""AR-001/002/004 offline read-path evidence, not broker/provider qualification."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.services import instrument_underwriting as u

N = "00000000-0000-4000-8000-000000000001"
A = "00000000-0000-4000-8000-000000000002"
OTHER = "00000000-0000-4000-8000-000000000003"
T = datetime(2026, 11, 20, 14, 45, tzinfo=UTC)


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setattr(u.settings, "MOMENTUM_UNDERWRITING_ORIGIN", "https://reference.invalid")
    monkeypatch.setattr(u.settings, "ALPACA_EXPECTED_ACCOUNT_NUMBER", "TEST")
    monkeypatch.setattr(u, "_cache", {})
    s = SimpleNamespace(
        acct=dict(
            id=N,
            account_number="TEST",
            status="ACTIVE",
            trading_blocked=False,
            account_blocked=False,
            trade_suspended_by_user=False,
        ),
        asset={
            "id": A,
            "symbol": "ABC",
            "class": "us_equity",
            "status": "active",
            "tradable": True,
            "exchange": "NASDAQ",
            "price_increment": "0.005",
        },
        record=dict(
            schemaVersion="ALPACA_PAPER_UNDERWRITING_V1",
            native=N,
            asset=A,
            symbol="ABC",
            securityType="US_LISTED_COMMON_STOCK",
            effectiveAt="2026-11-20T00:00:00Z",
            validUntil="2026-11-21T00:00:00Z",
            sectorSource="GICS",
            sector="Energy",
            sectorAsOf="2026-11-19T00:00:00Z",
            sectorEvidenceSha256="a" * 64,
            feeSource="ALPACA_ACCOUNT_FEE_SCHEDULE",
            feeScope="ALL_CHARGES_WHOLE_SHARE_LONG_ROUND_TRIP",
            feeAsOf="2026-11-18T00:00:00Z",
            feeEvidenceSha256="b" * 64,
            maxEntryNotionalUsd="5000",
            maxRoundTripFeeUsd="0.73",
        ),
        native_reads=[],
        requests=[],
        status=200,
    )

    async def read(path):
        s.native_reads.append(path)
        return {"/account": s.acct, "/assets/" + A: s.asset}[path]

    def handle(req):
        s.requests.append(req)
        return httpx.Response(s.status, stream=httpx.ByteStream(json.dumps(s.record).encode()))

    client = httpx.AsyncClient
    monkeypatch.setattr(u.paper, "read", read)
    monkeypatch.setattr(
        u.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    return s


async def test_resolution_and_conditional_revalidation(source):
    terms = await u.resolve(N, A, "ABC", T)
    assert (terms["eligible"], terms["tradable"], terms["tickUsd"]) == (True, True, "0.005")
    assert (terms["sector"], terms["feeUsd"], terms["maxEntryNotionalUsd"]) == (
        "Energy",
        "0.73",
        "5000",
    )
    assert terms["feeRef"] == "sha256:" + "b" * 64
    assert terms["sectorRef"] == "sha256:" + "a" * 64
    sha = hashlib.sha256(json.dumps(source.record).encode()).hexdigest()
    assert terms["referenceSha256"] == sha
    assert terms["validUntil"] == (T + timedelta(seconds=60)).isoformat()
    assert source.native_reads == ["/account", "/assets/" + A]
    req = source.requests[0]
    assert req.method == "GET"
    assert str(req.url) == f"https://reference.invalid/v1/alpaca-paper/2026-11-20/{N}/{A}.json"
    assert not {"authorization", "apca-api-key-id", "apca-api-secret-key"} & set(req.headers)
    source.status = 304
    assert await u.resolve(N, A, "ABC", T) == terms
    assert source.requests[-1].headers["if-none-match"] == f'"{sha}"'
    source.asset["tradable"] = False
    with pytest.raises(ValueError, match="ASSET_NOT_ELIGIBLE"):
        await u.resolve(N, A, "ABC", T)


@pytest.mark.parametrize(
    ("section", "change", "reason"),
    [
        ("acct", {"account_blocked": True}, "ACCOUNT_NOT_ELIGIBLE"),
        ("acct", {"id": OTHER}, "ALPACA_BINDING_CHANGED"),
        ("asset", {"symbol": "XYZ"}, "ASSET_MISMATCH"),
        ("asset", {"price_increment": None, "min_trade_increment": ".01"}, "TICK_UNVERIFIED"),
        ("asset", {"price_increment": "NaN"}, "TICK_UNVERIFIED"),
        ("asset", {"price_increment": "0"}, "TICK_UNVERIFIED"),
        ("asset", {"exchange": "OTC"}, "ASSET_NOT_ELIGIBLE"),
        ("asset", {"tradable": "true"}, "ASSET_NOT_ELIGIBLE"),
        ("record", {"native": OTHER}, "REFERENCE_IDENTITY_MISMATCH"),
        ("record", {"asset": OTHER}, "REFERENCE_IDENTITY_MISMATCH"),
        ("record", {"sectorSource": "guess"}, "REFERENCE_INVALID"),
        ("record", {"securityType": "ETF"}, "REFERENCE_INVALID"),
        ("record", {"feeScope": "COMMISSION_ONLY"}, "REFERENCE_INVALID"),
        ("record", {"feeEvidenceSha256": ""}, "REFERENCE_INVALID"),
        ("record", {"maxRoundTripFeeUsd": "-0.01"}, "REFERENCE_INVALID"),
        ("record", {"maxEntryNotionalUsd": "4999.99"}, "FEE_CAP_NOT_COVERED"),
        ("record", {"effectiveAt": "2026-11-21T00:00:00Z"}, "REFERENCE_NOT_CURRENT"),
        ("record", {"validUntil": T.isoformat()}, "REFERENCE_NOT_CURRENT"),
        ("record", {"sectorAsOf": T.isoformat()}, "REFERENCE_NOT_CURRENT"),
        ("record", {"validUntil": "2026-11-22T00:00:00Z"}, "REFERENCE_NOT_CURRENT"),
        ("record", {"validUntil": "2026-11-20T23:00:00"}, "REFERENCE_INVALID"),
        ("record", {"ignored": "a" * 8192}, "REFERENCE_TOO_LARGE"),
    ],
)
async def test_fail_closed(source, section, change, reason):
    getattr(source, section).update(change)
    with pytest.raises(ValueError, match=reason):
        await u.resolve(N, A, "ABC", T)


@pytest.mark.parametrize("status", [301, 404, 410, 429, 503])
async def test_never_fall_back_on_reference_error(source, status):
    await u.resolve(N, A, "ABC", T)
    source.status = status
    with pytest.raises(ValueError, match="REFERENCE_(MISSING|UNAVAILABLE)"):
        await u.resolve(N, A, "ABC", T)
    assert len(source.requests) == 2


async def test_cannot_reuse_other_accounts_cached_terms(source):
    await u.resolve(N, A, "ABC", T)
    source.acct["id"] = OTHER
    source.status = 304
    with pytest.raises(ValueError, match="REFERENCE_UNAVAILABLE"):
        await u.resolve(OTHER, A, "ABC", T)
    assert "if-none-match" not in source.requests[-1].headers


async def test_missing_native_tick_requires_corroborated_instrument_grid(source):
    source.asset.pop("price_increment")
    source.record.update(
        priceTickUsd="0.005",
        tickSource="ALPACA_INSTRUMENT_PRICE_GRID",
        tickEvidenceSha256="c" * 64,
        tickAsOf=source.record["effectiveAt"],
    )
    t = await u.resolve(N, A, "ABC", T)
    assert (t["tickUsd"], t["tickRef"]) == ("0.005", "sha256:" + "c" * 64)
    source.asset["price_increment"] = "0.01"
    with pytest.raises(ValueError, match="TICK_EVIDENCE_CONFLICT"):
        await u.resolve(N, A, "ABC", T)


async def test_reject_rewrite_rollback_and_expired_304(source):
    source.record["validUntil"] = (T + timedelta(seconds=15)).isoformat()
    terms = await u.resolve(N, A, "ABC", T)
    assert terms["validUntil"] == source.record["validUntil"]
    source.status = 304
    with pytest.raises(ValueError, match="REFERENCE_NOT_CURRENT"):
        await u.resolve(N, A, "ABC", T + timedelta(seconds=15))
    source.status = 200
    source.record.update(maxRoundTripFeeUsd="0")
    with pytest.raises(ValueError, match="DAILY_RECORD_CONFLICT"):
        await u.resolve(N, A, "ABC", T)
    source.record.update(
        effectiveAt="2026-11-21T00:00:00Z",
        validUntil="2026-11-22T00:00:00Z",
        feeAsOf="2026-11-17T00:00:00Z",
    )
    with pytest.raises(ValueError, match="REFERENCE_ROLLBACK"):
        await u.resolve(N, A, "ABC", T + timedelta(days=1))
    assert "if-none-match" not in source.requests[-1].headers


def test_duplicate_fee_keys_rejected():
    with pytest.raises(ValueError, match="REFERENCE_INVALID"):
        u._record(b'{"maxRoundTripFeeUsd":"10","maxRoundTripFeeUsd":"0"}')


@pytest.mark.parametrize("origin", ["", "http://reference.invalid", "https://key@ref.invalid"])
async def test_no_source_without_pinned_https_origin(source, monkeypatch, origin):
    monkeypatch.setattr(u.settings, "MOMENTUM_UNDERWRITING_ORIGIN", origin)
    with pytest.raises(ValueError, match="REFERENCE_ORIGIN_REQUIRED"):
        await u.resolve(N, A, "ABC", T)
    assert not source.requests


async def test_day_rollover_and_clock_rollback(source):
    await u.resolve(N, A, "ABC", T)
    source.record.update(effectiveAt="2026-11-21T00:00:00Z", validUntil="2026-11-22T00:00:00Z")
    await u.resolve(N, A, "ABC", T + timedelta(days=1))
    assert "if-none-match" not in source.requests[-1].headers
    with pytest.raises(ValueError, match="REFERENCE_ROLLBACK"):
        await u.resolve(N, A, "ABC", T)
    assert len(source.requests) == 2
