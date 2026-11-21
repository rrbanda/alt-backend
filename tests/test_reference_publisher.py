"""Offline standalone publisher checks. All identities, evidence and rates are test-only."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.brokers import alpaca_paper as paper
from app.services import reference_publisher as pub
from scripts.reference_publisher import create_app

N = "00000000-0000-4000-8000-000000000001"
A = "00000000-0000-4000-8000-000000000002"
T = datetime(2026, 11, 20, 13, tzinfo=UTC)
URL = f"/v1/alpaca-paper/{T.date()}/{N}/{A}.json"


@pytest.fixture
def case(tmp_path, monkeypatch):
    s = SimpleNamespace(
        store=tmp_path / "store",
        blobs=tmp_path / "sources",
        packet=tmp_path / "approved",
        now=T,
        calls=[],
        acct=dict(
            id=N,
            account_number="TEST",
            status="ACTIVE",
            account_blocked=False,
            trading_blocked=False,
            trade_suspended_by_user=False,
        ),
        asset={
            "id": A,
            "symbol": "TEST",
            "class": "us_equity",
            "exchange": "NYSE",
            "status": "active",
            "tradable": True,
        },
    )
    s.store.mkdir()
    s.blobs.mkdir()

    def blob(label):
        raw = f"offline evidence only: {label}".encode()
        digest = hashlib.sha256(raw).hexdigest()
        (s.blobs / digest).write_bytes(raw)
        return digest

    s.row = dict(
        schemaVersion="ALPACA_PAPER_UNDERWRITING_V2",
        native=N,
        asset=A,
        symbol="TEST",
        securityType="US_LISTED_COMMON_STOCK",
        effectiveAt=T.isoformat(),
        validUntil=(T + timedelta(hours=2)).isoformat(),
        sector="Energy",
        sectorSource="GICS",
        sectorAsOf=T.isoformat(),
        sectorEvidenceSha256=blob("sector"),
        feeSource="ALPACA_ACCOUNT_FEE_SCHEDULE",
        feeScope="STRESS_RESERVE_ESTIMATE",
        feeModel="STRESS_2X_SELL_V1",
        feeAsOf=T.isoformat(),
        feeEvidenceSha256=blob("schedule"),
        maxEntryNotionalUsd="5000",
        priceTickUsd="0.01",
        tickSource="ALPACA_COMPATIBLE_ORDER_GRID",
        tickAsOf=T.isoformat(),
        tickEvidenceSha256=blob("grid"),
        feeRates=[
            dict(
                code=c,
                side=side,
                basis=basis,
                rate="0.01",
                minimumUsd="0",
                capUsd=None,
                roundUpUsd="0.01",
            )
            for c, side, basis in [
                ("SEC", "SELL", "PRINCIPAL"),
                ("TAF", "SELL", "SHARES"),
                ("CAT", "BOTH", "SHARES"),
                ("COMMISSION", "BOTH", "FLAT"),
            ]
        ],
    )
    s.bundle = dict(
        record=s.row,
        licensedGicsReview=blob("gics review"),
        completeAccountScheduleReview=blob("fee review"),
        gridReview=blob("grid review"),
    )
    monkeypatch.setattr(paper.settings, "ALPACA_EXPECTED_ACCOUNT_NUMBER", "TEST")

    async def read(path):
        s.calls.append(path)
        return {"/account": s.acct, "/assets/" + A: s.asset}[path]

    monkeypatch.setattr(paper, "read", read)

    async def refresh(pin=None):
        raw = json.dumps(s.bundle).encode()
        s.packet.write_bytes(raw)
        return await pub.refresh(
            s.store,
            N,
            A,
            packet=s.packet,
            approved_sha=pin or hashlib.sha256(raw).hexdigest(),
            blobs=s.blobs,
            clock=lambda: s.now,
        )

    s.refresh = refresh
    s.client = lambda: TestClient(create_app(s.store, lambda: s.now))
    return s


async def test_sectorless_record_is_exclusive_to_one_share_aapl(case, monkeypatch):
    from decimal import Decimal

    from app.services import instrument_underwriting as u

    s = case
    s.row["schemaVersion"] = "ALPACA_PAPER_AAPL_MECHANICAL_V2"
    s.asset["symbol"] = s.row["symbol"] = "AAPL"
    for k in ("sector", "sectorAsOf", "sectorSource", "sectorEvidenceSha256"):
        del s.row[k]
    s.bundle["commonStockIdentityReview"] = s.bundle.pop("licensedGicsReview")
    raw = json.dumps(s.bundle).encode()
    s.packet.write_bytes(raw)
    args = dict(
        packet=s.packet,
        approved_sha=hashlib.sha256(raw).hexdigest(),
        blobs=s.blobs,
        clock=lambda: T,
    )
    with pytest.raises(ValueError, match="QUALIFICATION_REQUIRED"):
        await pub.refresh(s.store, N, A, **args)
    await pub.refresh(s.store, N, A, **args, mechanical=True)
    probe_url = URL.replace("alpaca-paper", "aapl-probe")
    assert s.client().get(probe_url).status_code == 200 and s.client().get(URL).status_code == 404
    with pytest.raises(ValueError, match="REFERENCE_INVALID"):
        u._record(s.client().get(probe_url).content)
    monkeypatch.setattr(u.settings, "MOMENTUM_UNDERWRITING_ORIGIN", "https://example.invalid")

    async def fetch(url, sha):
        assert url.endswith(probe_url)
        return s.client().get(probe_url).content

    monkeypatch.setattr(u, "_fetch", fetch)
    monkeypatch.setattr(u, "_cache", {})
    meta = await u.resolve_probe(N, A, "AAPL", T)
    assert "sector" not in meta and meta["purpose"] == "AAPL_MECHANICAL_ONLY"
    assert Decimal(u.priced_terms(meta, Decimal("100"), 1)["feeUsd"]) > 0
    with pytest.raises(ValueError):
        u.priced_terms(meta, Decimal("100"), 2)
    with pytest.raises(ValueError):
        await u.resolve_probe(N, A, "OTHER", T)
    # Removal of verified fees must invalidate the mechanical endpoint too.
    del s.bundle["completeAccountScheduleReview"]
    raw = json.dumps(s.bundle).encode()
    s.packet.write_bytes(raw)
    with pytest.raises(ValueError, match="QUALIFICATION_REQUIRED"):
        await pub.refresh(
            s.store,
            N,
            A,
            **(args | dict(approved_sha=hashlib.sha256(raw).hexdigest())),
            mechanical=True,
        )
    assert s.client().get(probe_url).status_code != 200


async def test_immutable_get_revalidation_restart_and_permanent_withdrawal(case):
    s = case
    assert s.client().get(URL).status_code == 404
    digest = await s.refresh()
    assert s.calls == ["/account", "/assets/" + A]
    r = s.client().get(URL)
    assert r.status_code == 200 and r.json() == s.row
    assert digest == hashlib.sha256(r.content).hexdigest()
    assert r.headers["etag"] == f'"{digest}"'
    assert "no-store" in r.headers["cache-control"]
    headers = {"If-None-Match": r.headers["etag"]}
    assert s.client().get(URL, headers=headers).status_code == 304
    assert s.client().post(URL).status_code == 405
    assert await s.refresh() == digest
    pub.withdraw(s.store, N, A, T.date())
    assert s.client().get(URL, headers=headers).status_code == 410
    with pytest.raises(ValueError, match="WITHDRAWN"):
        await s.refresh()


async def test_failure_blocks_even_cached_get_then_identical_retry(case):
    s = case
    sha = await s.refresh()
    with pytest.raises(ValueError, match="PIN_MISMATCH"):
        await s.refresh("0" * 64)
    assert s.client().get(URL, headers={"If-None-Match": f'"{sha}"'}).status_code == 404
    assert await s.refresh() == sha
    raw = (s.blobs / s.row["sectorEvidenceSha256"]).read_bytes()
    (s.blobs / s.row["sectorEvidenceSha256"]).write_bytes(raw + b"changed")
    with pytest.raises(ValueError, match="EVIDENCE_MISMATCH"):
        await s.refresh()
    assert s.client().get(URL).status_code == 404


async def test_material_change_withdraws_instead_of_rewrite(case):
    s = case
    await s.refresh()
    s.row["feeRates"][0]["rate"] = "0.02"
    with pytest.raises(ValueError, match="DAILY_RECORD_CONFLICT"):
        await s.refresh()
    assert s.client().get(URL).status_code == 410
    s.row["feeRates"][0]["rate"] = "0.01"
    with pytest.raises(ValueError, match="WITHDRAWN"):
        await s.refresh()


@pytest.mark.parametrize(
    "field,value",
    [
        ("sectorAsOf", (T - timedelta(days=1)).isoformat()),
        ("feeAsOf", (T + timedelta(minutes=1)).isoformat()),
        ("tickAsOf", (T - timedelta(days=1)).isoformat()),
        ("validUntil", (T + timedelta(hours=12)).isoformat()),
        ("symbol", "bad"),
        ("native", A),
        ("maxEntryNotionalUsd", "4999.99"),
        ("securityType", "ETF"),
        ("priceTickUsd", "0.005"),
        ("regulatoryTickUsd", "0.005"),
        ("feeRates", []),
        ("feeScope", "ALL_CHARGES_WHOLE_SHARE_LONG_ROUND_TRIP"),
    ],
)
async def test_invalid_records_never_publish(case, field, value):
    case.row[field] = value
    with pytest.raises(ValueError):
        await case.refresh()
    assert case.client().get(URL).status_code == 404 and not case.calls


async def test_same_day_expiry_midnight_and_regulatory_grid_are_separate(case):
    s = case
    s.row.update(regulatoryTickUsd="0.005", regulatoryTickRef=s.row["tickEvidenceSha256"])
    s.asset["price_increment"] = "0.005"
    sha = await s.refresh()
    assert s.client().get(URL).json()["priceTickUsd"] == "0.01"
    s.now += timedelta(hours=2)
    assert s.client().get(URL, headers={"If-None-Match": f'"{sha}"'}).status_code == 410
    s.now += timedelta(days=1)
    assert s.client().get(URL).status_code == 404
    with pytest.raises(ValueError):
        await s.refresh()
    s.now = T
    with pytest.raises(ValueError, match="ROLLBACK"):
        await s.refresh()


@pytest.mark.parametrize(
    "part,key,value",
    [
        ("acct", "id", A),
        ("acct", "trading_blocked", 0),
        ("asset", "symbol", "OTHER"),
        ("asset", "tradable", False),
        ("asset", "exchange", "OTC"),
        ("asset", "price_increment", "0.03"),
    ],
)
async def test_native_rejection(case, part, key, value):
    from fastapi import HTTPException

    getattr(case, part)[key] = value
    with pytest.raises((ValueError, HTTPException)):
        await case.refresh()
    assert case.client().get(URL).status_code == 404


async def test_interrupted_refresh_not_served_after_restart(case, monkeypatch):
    await case.refresh()

    async def interrupt(*_):
        assert case.client().get(URL).status_code == 503
        raise KeyboardInterrupt

    monkeypatch.setattr(pub, "_native", interrupt)
    with pytest.raises(KeyboardInterrupt):
        await case.refresh()
    assert case.client().get(URL).status_code == 404


async def test_resolver_consumes_actual_publisher_response_and_sees_withdrawal(case, monkeypatch):
    import httpx

    from app.services import instrument_underwriting as resolver

    await case.refresh()
    origin = "https://publisher.invalid"
    monkeypatch.setattr(resolver.settings, "MOMENTUM_UNDERWRITING_ORIGIN", origin)
    monkeypatch.setattr(resolver, "_cache", {})
    # Preserve the resolver's streaming GET and status/ETag logic. No network.
    client = httpx.AsyncClient
    server = case.client()
    statuses = []

    def handle(req):
        result = server.get(req.url.path, headers=req.headers)
        statuses.append(result.status_code)
        return httpx.Response(
            result.status_code, headers=result.headers, stream=httpx.ByteStream(result.content)
        )

    monkeypatch.setattr(
        resolver.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handle), **kw),
    )
    terms = await resolver.resolve(N, A, "TEST", T)
    assert terms["feeModel"] == "STRESS_2X_SELL_V1" and terms["feeRates"] == case.row["feeRates"]
    assert await resolver.resolve(N, A, "TEST", T) == terms
    pub.withdraw(case.store, N, A, T.date())
    with pytest.raises(ValueError, match="REFERENCE_MISSING"):
        await resolver.resolve(N, A, "TEST", T)
    assert statuses == [200, 304, 410]


async def test_local_read_only_swing_store_honors_withdrawal(case, monkeypatch):
    from app.services import instrument_underwriting as resolver

    await case.refresh()
    monkeypatch.setattr(resolver.settings, "MOMENTUM_SWING_REFERENCE_STORE", str(case.store))
    monkeypatch.setattr(resolver, "_cache", {})
    assert (await resolver.resolve(N, A, "TEST", T))["sectorRef"].startswith("sha256:")
    pub.withdraw(case.store, N, A, T.date())
    with pytest.raises(ValueError, match="SWING_REFERENCE_NOT_CURRENT"):
        await resolver.resolve(N, A, "TEST", T)


async def test_damaged_archive_not_served_or_overwritten(case):
    s = case
    sha = await s.refresh()
    path = next(s.store.glob("*/*.json"))
    archive = json.loads(path.read_bytes())
    archive["record"]["sector"] = "Materials"
    path.write_text(json.dumps(archive))
    assert s.client().get(URL, headers={"If-None-Match": f'"{sha}"'}).status_code == 503
    with pytest.raises(ValueError, match="ARCHIVE_INTEGRITY_FAILURE"):
        await s.refresh()
    assert json.loads(path.read_bytes())["record"]["sector"] == "Materials"


@pytest.mark.parametrize("change", ["duplicate", "missing-code", "zero-quantum", "inverted-cap"])
async def test_rate_card_completeness(case, change):
    rates = case.row["feeRates"]
    if change == "duplicate":
        rates.append(rates[0])
    elif change == "missing-code":
        rates[0]["code"] = "OTHER"
    elif change == "zero-quantum":
        rates[0]["roundUpUsd"] = "0"
    else:
        rates[0].update(minimumUsd="1", capUsd="0.01")
    with pytest.raises(ValueError):
        await case.refresh()
    assert case.client().get(URL).status_code == 404
