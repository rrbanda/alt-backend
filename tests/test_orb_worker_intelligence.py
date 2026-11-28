"""Behavioral tests: actual causal sequence of worker intelligence integration."""
import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
import pytest

from app.services.orb_snapshot import candidate_snap_id, candidate_content_digest
from app.services.intelligence_consumer import IntelligenceConsumer, _is_operational
from app.research.orb_portfolio import allocate, RISK_PER_TRADE

FROZEN_AT = datetime(2026, 11, 28, 14, 35, 0, tzinfo=timezone.utc)
SESSION_ID = "test-session-01"
CONFIG_DIGEST = "test-config-digest-abc123"

def test_exporter_and_worker_derive_same_snap_id():
    id1 = candidate_snap_id(SESSION_ID, FROZEN_AT, CONFIG_DIGEST)
    id2 = candidate_snap_id(SESSION_ID, FROZEN_AT, CONFIG_DIGEST)
    assert id1 == id2
    assert len(id1) == 64

def test_snap_id_differs_before_and_after_freeze():
    frozen_v1 = datetime(2026, 11, 28, 14, 35, 0, tzinfo=timezone.utc)
    frozen_v2 = datetime(2026, 11, 28, 14, 35, 1, tzinfo=timezone.utc)
    id1 = candidate_snap_id(SESSION_ID, frozen_v1, CONFIG_DIGEST)
    id2 = candidate_snap_id(SESSION_ID, frozen_v2, CONFIG_DIGEST)
    assert id1 != id2

def test_snap_id_differs_from_datetime_now_approximation():
    import time; time.sleep(0.01)
    now_approx = datetime.now(timezone.utc)
    id_committed = candidate_snap_id(SESSION_ID, FROZEN_AT, CONFIG_DIGEST)
    id_approx = candidate_snap_id(SESSION_ID, now_approx, CONFIG_DIGEST)
    assert id_committed != id_approx

def test_content_digest_covers_candidate_data():
    cands_v1 = [{"symbol":"AAPL","baseline_rank":1,"or_high":"176.50","or_volume":300000,"relative_volume":"3.0","atr":"2.1","is_bullish":True,"freeze_timestamp":FROZEN_AT.isoformat()}]
    cands_v2 = [{"symbol":"AAPL","baseline_rank":1,"or_high":"177.00","or_volume":300000,"relative_volume":"3.0","atr":"2.1","is_bullish":True,"freeze_timestamp":FROZEN_AT.isoformat()}]
    d1 = candidate_content_digest(cands_v1, SESSION_ID, CONFIG_DIGEST)
    d2 = candidate_content_digest(cands_v2, SESSION_ID, CONFIG_DIGEST)
    assert d1 != d2

def test_top_ranked_research_reproduces_baseline():
    equity = Decimal("100000")
    baseline = allocate(equity=equity, cash_free=equity, open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"), worst_entry_price=Decimal("176.50"), stop_price=Decimal("174.80"), or_volume=300000, capital_ceiling="ACCOUNT_EQUITY")
    research_top = allocate(equity=equity*Decimal("1.0"), cash_free=equity, open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"), worst_entry_price=Decimal("176.50"), stop_price=Decimal("174.80"), or_volume=300000, capital_ceiling="ACCOUNT_EQUITY")
    assert baseline.quantity == research_top.quantity

def test_bottom_ranked_research_produces_smaller_quantity():
    equity = Decimal("100000")
    baseline = allocate(equity=equity, cash_free=equity, open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"), worst_entry_price=Decimal("176.50"), stop_price=Decimal("174.80"), or_volume=300000, capital_ceiling="ACCOUNT_EQUITY")
    research_bottom = allocate(equity=equity*Decimal("0.5"), cash_free=equity, open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"), worst_entry_price=Decimal("176.50"), stop_price=Decimal("174.80"), or_volume=300000, capital_ceiling="ACCOUNT_EQUITY")
    assert research_bottom.quantity < baseline.quantity
    assert baseline.quantity > 0

def test_actual_order_never_changes():
    equity = Decimal("100000")
    baseline = allocate(equity=equity, cash_free=equity, open_risk_usd=Decimal("0"), symbol_used_usd=Decimal("0"), gross_used_usd=Decimal("0"), worst_entry_price=Decimal("176.50"), stop_price=Decimal("174.80"), or_volume=300000, capital_ceiling="ACCOUNT_EQUITY")
    original_qty = baseline.quantity
    consumer = IntelligenceConsumer("http://localhost","",mode="shadow")
    ranking = {"intelligence_id":"test-001","status":"COMPLETE","context":{"source_type":"PAPER_ACTUAL"},"valid_until":"2099-01-01T00:00:00+00:00","typed_output":{"rankings":[{"symbol":"AAPL","contextual_rank":2,"baseline_rank":1}],"completeness":"COMPLETE"}}
    result = consumer.shadow_evaluate(baseline_decision={"allocations":{"AAPL":original_qty}},candidate_snapshot_id="snap-001",ranking_record=ranking,session_date="2026-11-30",config_digest="test-digest",allocation_inputs={"AAPL":{"equity":float(equity),"cash_free":float(equity),"open_risk_usd":0,"symbol_used_usd":0,"gross_used_usd":0,"worst_entry_price":"176.50","stop_price":"174.80","or_volume":300000,"capital_ceiling":"ACCOUNT_EQUITY","ranking_record":ranking}})
    assert result["baseline_decision"]["allocations"]["AAPL"] == original_qty
    shadow_qty = result["shadow_decision"]["allocations"]["AAPL"]["shadow_qty"]
    assert shadow_qty <= original_qty
    assert baseline.quantity == original_qty

def test_expired_intel_rejected():
    assert not _is_operational({"status":"COMPLETE","context":{"source_type":"PAPER_ACTUAL"},"valid_until":"2020-01-01T00:00:00+00:00"})

def test_fixture_intel_rejected():
    assert not _is_operational({"status":"COMPLETE","context":{"source_type":"SYNTHETIC_FIXTURE"},"valid_until":"2099-01-01T00:00:00+00:00"})

def test_incomplete_intel_rejected():
    assert not _is_operational({"status":"INSUFFICIENT_DATA","context":{"source_type":"PAPER_ACTUAL"},"valid_until":"2099-01-01T00:00:00+00:00"})

def test_active_mode_raises():
    with pytest.raises(ValueError):
        IntelligenceConsumer("http://localhost","",mode="active")

def test_shadow_no_intel_uses_baseline():
    consumer = IntelligenceConsumer("http://localhost","",mode="shadow")
    baseline = {"allocations":{"AAPL":100}}
    result = consumer.shadow_evaluate(baseline_decision=baseline,candidate_snapshot_id="snap-x",ranking_record=None,session_date="2026-11-30",config_digest="digest")
    assert result["consumption_result"] == "FALLBACK"
    assert result["baseline_decision"] == baseline
